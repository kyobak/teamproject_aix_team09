"""CVAT YOLO 1.1 라벨 zip과 블러 사진을 짝지어 장소 단위로 나눈 D2 학습셋을 만든다 (#13).

사진은 열어 보지 않고 이름으로만 짝지어 복사한다. 라벨 파일 이름은 `클립ID_프레임번호.txt` 이고
사진은 `frames/<클립ID>/<프레임번호>.jpg` 에 있다 (docs/labeling-guide.md 파일 규칙, docs/blur-extract.md).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

# docs/labeling-guide.md 의 클래스 번호. 확정 후에는 바꾸지 않는다.
CLASS_NAMES = ("ped_red", "ped_green", "ped_off", "car_signal", "paving_line", "paving_dot")
SPLITS = ("train", "val", "test")
_FRAME = re.compile(r"\d+")
_TALKV_CODE = re.compile(r"dJMca(\w{6})")


class DatasetError(ValueError):
    """학습셋을 만들 수 없는 문제. 모든 문제를 모아 한 번에 알린다."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass
class LabelFile:
    stem: str
    clip: str
    frame: str
    lines: list[str]
    source: str


@dataclass
class Summary:
    images: dict[str, int] = field(default_factory=dict)
    empty: dict[str, int] = field(default_factory=dict)
    boxes: dict[str, dict[str, int]] = field(default_factory=dict)
    clips: dict[str, list[str]] = field(default_factory=dict)
    places: dict[str, list[str]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    excluded_files: int = 0


def split_stem(stem: str) -> tuple[str, str] | None:
    """`클립ID_프레임번호` → (클립ID, 프레임번호). 클립ID 안의 `_` 는 그대로 둔다."""
    clip, sep, frame = stem.rpartition("_")
    if not sep or not clip or not _FRAME.fullmatch(frame):
        return None
    return clip, frame


def resolve_clip(name: str, folders: set[str]) -> str | None:
    """라벨·clips.csv 의 클립 이름을 사진 폴더 이름으로 맞춘다.

    폴더 이름 전체가 기본이고, 카톡 영상은 공지에서 쓰는 6글자 코드(예: BvL4Yx)도 받는다.
    """
    if name in folders:
        return name
    matches = [folder for folder in folders if (code := _TALKV_CODE.search(folder)) and code.group(1) == name]
    return matches[0] if len(matches) == 1 else None


def check_line(line: str) -> str | None:
    parts = line.split()
    if len(parts) != 5:
        return "값이 5개가 아님"
    try:
        cls = int(parts[0])
        x, y, w, h = (float(value) for value in parts[1:])
    except ValueError:
        return "숫자가 아님"
    if not 0 <= cls < len(CLASS_NAMES):
        return f"클래스 번호 {cls} 가 0~{len(CLASS_NAMES) - 1} 밖"
    if not all(0.0 <= value <= 1.0 for value in (x, y, w, h)) or w <= 0 or h <= 0:
        return "좌표가 0~1 밖이거나 너비·높이가 0"
    return None


def read_zip(path: Path, problems: list[str]) -> list[LabelFile]:
    """CVAT YOLO 1.1 내보내기 zip 에서 obj.names 순서를 확인하고 라벨 txt 를 읽는다.

    이름은 `클립ID_번호.txt` 가 기본이고, 클립 폴더 안에 `번호.txt` 만 있는 형식도 받는다.
    """
    files = []
    with zipfile.ZipFile(path) as archive:
        names = [PurePosixPath(n) for n in archive.namelist() if not n.endswith("/")]
        name_files = [n for n in names if n.name == "obj.names"]
        if len(name_files) != 1:
            problems.append(f"{path.name}: obj.names 가 없음 (YOLO 1.1 로 내보낸 zip 인지 확인)")
            return []
        classes = archive.read(str(name_files[0])).decode("utf-8").split()
        if tuple(classes) != CLASS_NAMES:
            problems.append(f"{path.name}: 클래스 순서가 다름 {classes} (기대: {list(CLASS_NAMES)})")
            return []
        for name in names:
            if name.suffix != ".txt" or name.name in {"train.txt", "valid.txt", "test.txt"}:
                continue
            parsed = split_stem(name.stem)
            if parsed is None and _FRAME.fullmatch(name.stem) and not name.parent.name.startswith("obj_"):
                # 공지 전 형식: obj_train_data/<클립ID>/<번호>.txt (클립 폴더 안에 번호만)
                parsed = (name.parent.name, name.stem)
            if parsed is None:
                problems.append(f"{path.name}: {name.name} 에 클립ID 가 없음 (`클립ID_프레임번호` 규칙)")
                continue
            text = archive.read(str(name)).decode("utf-8")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            for number, line in enumerate(lines, 1):
                if (reason := check_line(line)) is not None:
                    problems.append(f"{path.name}: {name.name} {number}행 {reason}: {line}")
            files.append(LabelFile(name.stem, parsed[0], parsed[1], lines, path.name))
    return files


def read_clips(path: Path, folders: set[str], problems: list[str]) -> dict[str, str]:
    """clips.csv(clip_id, place) → {사진 폴더 이름: 장소}."""
    places: dict[str, str] = {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not {"clip_id", "place"} <= set(reader.fieldnames):
            raise DatasetError([f"{path}: clip_id, place 열이 필요함 (현재: {reader.fieldnames})"])
        for row in reader:
            name, place = row["clip_id"].strip(), row["place"].strip()
            if not name:
                continue
            folder = resolve_clip(name, folders)
            if folder is None:
                problems.append(f"clips.csv: {name} 에 맞는 사진 폴더가 없음")
                continue
            if not place:
                problems.append(f"clips.csv: {name} 의 장소가 비어 있음")
                continue
            if folder in places and places[folder] != place:
                problems.append(f"clips.csv: {name} 이 장소 {places[folder]}·{place} 두 곳에 있음")
            places[folder] = place
    return places


def build_dataset(
    labels_dir: Path,
    frames_dir: Path,
    clips_csv: Path,
    out_dir: Path,
    *,
    test_places: list[str],
    val_places: list[str],
    exclude: list[str] = (),
    repo_labels: Path | None = None,
    splits_dir: Path | None = None,
) -> Summary:
    if set(test_places) & set(val_places):
        raise DatasetError([f"test 와 val 장소가 겹침: {sorted(set(test_places) & set(val_places))}"])
    if not test_places or not val_places:
        raise DatasetError(["--test-places 와 --val-places 를 하나 이상 지정해야 함"])
    if out_dir.exists() and any(out_dir.iterdir()):
        raise DatasetError([f"출력 폴더가 비어 있지 않음: {out_dir} (지우고 다시 실행)"])

    # _reject 는 검수에서 뺀 사진 폴더라 넣지 않는다. 카톡 클립 폴더는 `_talkv_` 로 시작하므로 이름 전체로 비교.
    folders = {path.name for path in frames_dir.iterdir() if path.is_dir() and path.name != "_reject"}
    problems: list[str] = []
    zips = sorted(labels_dir.rglob("*.zip"))
    if not zips:
        raise DatasetError([f"{labels_dir} 아래에 라벨 zip 이 없음"])
    label_files = [item for path in zips for item in read_zip(path, problems)]
    places = read_clips(clips_csv, folders, problems)

    summary = Summary()
    excluded = {resolve_clip(name, folders) or name for name in exclude}
    seen: dict[str, str] = {}
    plan: list[tuple[str, LabelFile, Path]] = []
    for item in label_files:
        folder = resolve_clip(item.clip, folders)
        if folder is None:
            problems.append(f"{item.source}: {item.stem} 의 클립 {item.clip} 사진 폴더가 없음")
            continue
        if folder != item.clip:
            summary.aliases[item.clip] = folder
        if folder in excluded:
            summary.excluded_files += 1
            continue
        stem = f"{folder}_{item.frame}"
        if stem in seen:
            problems.append(f"같은 프레임 라벨이 두 번 있음: {stem} ({seen[stem]}, {item.source})")
            continue
        seen[stem] = item.source
        image = frames_dir / folder / f"{item.frame}.jpg"
        if not image.is_file():
            problems.append(f"{item.source}: {item.stem} 의 사진이 없음 ({image})")
            continue
        place = places.get(folder)
        if place is None:
            problems.append(f"clips.csv 에 {folder} 의 장소가 없음")
            continue
        split = "test" if place in test_places else "val" if place in val_places else "train"
        plan.append((split, LabelFile(stem, folder, item.frame, item.lines, item.source), image))
    if problems:
        raise DatasetError(problems)

    missing = [p for p in [*test_places, *val_places] if p not in set(places.values())]
    if missing:
        raise DatasetError([f"clips.csv 에 없는 장소: {missing}"])
    used = Counter(split for split, _, _ in plan)
    if not all(used[split] for split in SPLITS):
        raise DatasetError([f"비어 있는 분할이 있음: { {s: used[s] for s in SPLITS} }"])

    for split in SPLITS:
        (out_dir / "images" / split).mkdir(parents=True, exist_ok=True)
        (out_dir / "labels" / split).mkdir(parents=True, exist_ok=True)
        summary.images[split] = summary.empty[split] = 0
        summary.boxes[split] = dict.fromkeys(CLASS_NAMES, 0)
    split_clips: dict[str, set[str]] = defaultdict(set)
    split_stems: dict[str, list[str]] = defaultdict(list)
    for split, item, image in sorted(plan, key=lambda entry: (entry[0], entry[1].stem)):
        shutil.copy2(image, out_dir / "images" / split / f"{item.stem}.jpg")
        text = "".join(f"{line}\n" for line in item.lines)
        (out_dir / "labels" / split / f"{item.stem}.txt").write_text(text, encoding="utf-8")
        summary.images[split] += 1
        summary.empty[split] += not item.lines
        for line in item.lines:
            summary.boxes[split][CLASS_NAMES[int(line.split()[0])]] += 1
        split_clips[split].add(item.clip)
        split_stems[split].append(item.stem)
        if repo_labels is not None:
            repo_labels.mkdir(parents=True, exist_ok=True)
            (repo_labels / f"{item.stem}.txt").write_text(text, encoding="utf-8")
    for split in SPLITS:
        summary.clips[split] = sorted(split_clips[split])
        summary.places[split] = sorted({places[clip] for clip in split_clips[split]})
    # test 장소마다 사진 목록: #13 완료 조건 "테스트 장소 2곳에서 재현율" 을 장소별로 잰다.
    for place in summary.places["test"]:
        images = [
            (out_dir / "images" / "test" / f"{stem}.jpg").resolve().as_posix()
            for stem in split_stems["test"]
            if places[stem.rpartition("_")[0]] == place
        ]
        (out_dir / f"test_{place}.txt").write_text("".join(f"{image}\n" for image in images), encoding="utf-8")
    if splits_dir is not None:
        splits_dir.mkdir(parents=True, exist_ok=True)
        for split in SPLITS:
            (splits_dir / f"{split}.txt").write_text("".join(f"{s}\n" for s in split_stems[split]), encoding="utf-8")

    names = "\n".join(f"  {index}: {name}" for index, name in enumerate(CLASS_NAMES))
    (out_dir / "data.yaml").write_text(
        f"# tools/build_dataset.py 로 생성. 장소 단위 분할 (CONTRIBUTING.md 7절)\n"
        f"path: {out_dir.resolve().as_posix()}\ntrain: images/train\nval: images/val\ntest: images/test\n"
        f"names:\n{names}\n",
        encoding="utf-8",
    )
    (out_dir / "summary.json").write_text(json.dumps(summary.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def print_summary(summary: Summary) -> None:
    print(f"{'분할':<6}{'사진':>6}{'빈 사진':>8}" + "".join(f"{name:>13}" for name in CLASS_NAMES) + "  장소")
    for split in SPLITS:
        boxes = "".join(f"{summary.boxes[split][name]:>13}" for name in CLASS_NAMES)
        places = ",".join(summary.places[split])
        print(f"{split:<6}{summary.images[split]:>6}{summary.empty[split]:>8}{boxes}  {places}")
    print("클립 수: " + ", ".join(f"{split} {len(summary.clips[split])}" for split in SPLITS))
    if summary.aliases:
        pairs = ", ".join(f"{code}→{folder}" for code, folder in sorted(summary.aliases.items()))
        print(f"6글자 코드 → 폴더 이름으로 맞춘 클립: {pairs}")
    if summary.excluded_files:
        print(f"제외 클립(--exclude)의 라벨 {summary.excluded_files}개는 넣지 않음")
    if not summary.boxes["test"]["ped_red"] or not summary.boxes["test"]["ped_green"]:
        print("경고: test 에 ped_red 또는 ped_green 박스가 없음. 재현율 90% 조건을 잴 수 없음")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, required=True, help="CVAT YOLO 1.1 zip 폴더 (하위 폴더 포함)")
    parser.add_argument("--frames", type=Path, required=True, help="frames/<클립ID>/<번호>.jpg 의 frames 폴더")
    parser.add_argument("--clips", type=Path, default=Path("data/clips.csv"), help="clip_id,place 열이 있는 CSV")
    parser.add_argument("--out", type=Path, default=Path("data/d2_dataset"), help="학습셋 출력 폴더 (git 제외 경로)")
    parser.add_argument("--test-places", nargs="+", required=True)
    parser.add_argument("--val-places", nargs="+", required=True)
    parser.add_argument("--exclude", nargs="*", default=[], help="넣지 않을 클립 (폴더 이름 또는 6글자 코드)")
    parser.add_argument("--repo-labels", type=Path, help="저장소에 올릴 라벨 txt 사본 폴더 (예: data/labels/yolo)")
    parser.add_argument("--splits", type=Path, help="분할 목록 폴더 (예: data/splits)")
    args = parser.parse_args()
    try:
        summary = build_dataset(
            args.labels,
            args.frames,
            args.clips,
            args.out,
            test_places=args.test_places,
            val_places=args.val_places,
            exclude=args.exclude,
            repo_labels=args.repo_labels,
            splits_dir=args.splits,
        )
    except DatasetError as error:
        print(f"학습셋을 만들지 않았습니다. 문제 {len(error.problems)}개:")
        for problem in error.problems:
            print(f"  - {problem}")
        raise SystemExit(1) from None
    print_summary(summary)
    print(f"완료: {args.out / 'data.yaml'}")


if __name__ == "__main__":
    main()
