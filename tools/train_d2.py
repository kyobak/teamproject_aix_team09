"""D2: 장소 단위 학습셋으로 YOLO11n 을 fine-tune 하고 test 장소의 보행 신호 재현율을 잰다 (#13).

완료 조건: test 장소에서 ped_red·ped_green 재현율 90% 이상, 색상 증강을 끈 설정 파일(configs/d2_train.yaml).
재현율은 앱이 실제로 쓸 확신도 기준(설정 judge_conf, IoU 0.5)에서 잰다. 같은 기준의 정밀도도 함께 남긴다.
Ultralytics 기본 recall 은 "모든 클래스 평균 F1 이 가장 큰 확신도" 기준이라, 성능이 낮은 다른 클래스(점자블록 등)에
끌려 보행 신호 재현율이 낮게 나올 수 있어 참고값으로만 둔다.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import yaml

TARGET_CLASSES = ("ped_red", "ped_green")
TARGET_RECALL = 0.90
# 바꾸면 라벨이 틀린 사진이 되는 증강. 0 이 아니면 학습을 시작하지 않는다.
SAFETY_ZERO = ("hsv_h", "flipud")
DEFAULT_JUDGE_CONF = 0.25  # 설정 judge_conf 가 없을 때. 이 스크립트만 쓰고 Ultralytics 에는 넘기지 않는다


def load_config(path: Path) -> dict:
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    unsafe = [key for key in SAFETY_ZERO if float(config.get(key, -1)) != 0.0]
    if unsafe:
        raise ValueError(f"{path}: {unsafe} 는 0 이어야 합니다 (색·위아래 위치 보존)")
    for key in ("model", "data"):
        if not config.get(key):
            raise ValueError(f"{path}: {key} 가 필요합니다")
    return config


def project_dir(config: dict) -> str:
    """Ultralytics 8.4 는 상대 project 앞에 runs/detect/ 를 붙인다. git 제외 경로(models/)에 남도록 절대 경로로 준다."""
    return str(Path(config.get("project", "models/d2_runs")).resolve())


def recall_by_class(metrics) -> dict[str, float]:
    """Ultralytics DetMetrics → {클래스 이름: 재현율}. test 에 없는 클래스는 빠진다."""
    names = metrics.names
    return {
        names[int(index)]: float(recall) for index, recall in zip(metrics.ap_class_index, metrics.box.r, strict=True)
    }


def at_conf(metrics, conf: float) -> dict[str, dict[str, float]]:
    """확신도 conf 에서 클래스별 재현율·정밀도 (IoU 0.5). PR 곡선(box.r_curve·p_curve, x=box.px)에서 읽는다."""
    names, box = metrics.names, metrics.box
    return {
        names[int(index)]: {
            "recall": float(np.interp(conf, box.px, box.r_curve[row])),
            "precision": float(np.interp(conf, box.px, box.p_curve[row])),
        }
        for row, index in enumerate(metrics.ap_class_index)
    }


def judge(recalls: dict[str, float]) -> tuple[bool, list[str]]:
    lines, passed = [], True
    for name in TARGET_CLASSES:
        value = recalls.get(name)
        ok = value is not None and value >= TARGET_RECALL
        passed &= ok
        shown = "없음(test 에 박스 없음)" if value is None else f"{value:.1%}"
        lines.append(f"{name}: {shown} {'통과' if ok else '미달'}")
    return passed, lines


def evaluate(
    weights: Path,
    data_yaml: Path,
    device: str,
    out_dir: Path,
    judge_places: list[str] | None = None,
    judge_conf: float = DEFAULT_JUDGE_CONF,
) -> dict:
    """test 전체와 test 장소별 재현율. 장소별 목록은 build_dataset 이 만든 test_<장소>.txt."""
    from ultralytics import YOLO

    data = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    root = Path(data["path"])
    targets = {"test 전체": data_yaml}
    for listing in sorted(root.glob("test_*.txt")):
        place_yaml = root / f"data_{listing.stem}.yaml"
        place_yaml.write_text(yaml.safe_dump({**data, "test": listing.as_posix()}, allow_unicode=True), "utf-8")
        targets[f"장소 {listing.stem.removeprefix('test_')}"] = place_yaml
    model = YOLO(str(weights))
    report = {}
    for label, target in targets.items():
        metrics = model.val(
            data=str(target),
            split="test",
            device=device,
            plots=False,
            verbose=False,
            project=str(out_dir.resolve()),  # 기본값이면 git 제외가 아닌 runs/ 에 폴더가 생긴다
            name="test_eval",
            exist_ok=True,
        )
        operating = at_conf(metrics, judge_conf)
        passed, lines = judge({name: values["recall"] for name, values in operating.items()})
        counted = label == "test 전체" or judge_places is None or label.removeprefix("장소 ") in judge_places
        report[label] = {
            "judge_conf": judge_conf,
            "at_judge_conf": operating,
            "recall_at_max_f1": recall_by_class(metrics),
            "passed": passed,
            "counted": counted,
        }
        precision = " / ".join(
            f"{name} 정밀도 {operating[name]['precision']:.1%}" for name in TARGET_CLASSES if name in operating
        )
        note = "" if counted else "  (참고용, 판정 제외)"
        print(f"[{label}] 확신도 {judge_conf} 기준 " + " / ".join(lines) + f"  ({precision}){note}")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/d2_train.yaml"))
    parser.add_argument("--epochs", type=int, help="설정 파일 값 대신 쓸 에포크 수 (짧은 시험용)")
    parser.add_argument("--eval-only", type=Path, metavar="WEIGHTS", help="학습 없이 이 가중치로 test 재현율만 잰다")
    parser.add_argument(
        "--judge-places", nargs="+", help="완료 판정에 쓸 test 장소 (#13: 테스트 장소 2곳). 없으면 모든 test 장소"
    )
    args = parser.parse_args()
    config = load_config(args.config)
    judge_conf = float(config.pop("judge_conf", DEFAULT_JUDGE_CONF))
    if args.epochs:
        config["epochs"] = args.epochs
    model_path, data_yaml = Path(config.pop("model")), Path(config["data"])
    if not data_yaml.is_file():
        raise SystemExit(f"학습셋이 없습니다: {data_yaml}. tools/build_dataset.py 를 먼저 실행하세요.")

    if args.eval_only:
        weights, out_dir = args.eval_only, args.eval_only.parent.parent
    else:
        if not model_path.is_file():
            raise SystemExit(f"시작 가중치가 없습니다: {model_path}. docs/d1.md 의 다운로드 명령을 먼저 실행하세요.")
        from ultralytics import YOLO

        model = YOLO(str(model_path))
        model.train(**{**config, "project": project_dir(config)})
        weights, out_dir = Path(model.trainer.best), Path(model.trainer.save_dir)
        print(f"학습 완료: {weights}")

    report = evaluate(weights, data_yaml, str(config.get("device", "cpu")), out_dir, args.judge_places, judge_conf)
    passed = all(entry["passed"] for entry in report.values() if entry["counted"])
    (out_dir / "test_recall.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    verdict = "충족" if passed else "미충족"
    print(f"#13 완료 조건(재현율 {TARGET_RECALL:.0%} 이상): {verdict} → {out_dir / 'test_recall.json'}")


if __name__ == "__main__":
    main()
