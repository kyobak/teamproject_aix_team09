"""D2 학습 설정 안전장치와 재현율 판정을 Ultralytics 없이 검증한다 (#13)."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tools.train_d2 import at_conf, judge, load_config, project_dir, recall_by_class

ROOT = Path(__file__).resolve().parents[1]


def test_repo_config_turns_off_hue_and_vertical_flip():
    config = load_config(ROOT / "configs" / "d2_train.yaml")
    assert config["hsv_h"] == 0.0 and config["flipud"] == 0.0
    assert str(config["project"]).startswith("models/")


@pytest.mark.parametrize(
    "text", ["model: m.pt\ndata: d.yaml\nhsv_h: 0.015\nflipud: 0\n", "model: m.pt\ndata: d.yaml\n"]
)
def test_refuses_config_that_can_swap_colour_or_position(tmp_path: Path, text):
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="0 이어야"):
        load_config(path)


def test_recall_by_class_maps_present_classes_only():
    metrics = SimpleNamespace(
        names={0: "ped_red", 1: "ped_green", 3: "car_signal"},
        ap_class_index=[0, 1, 3],
        box=SimpleNamespace(r=[0.95, 0.88, 0.5]),
    )
    assert recall_by_class(metrics) == {"ped_red": 0.95, "ped_green": 0.88, "car_signal": 0.5}


def test_judge_needs_both_pedestrian_colours_at_ninety_percent():
    assert judge({"ped_red": 0.9, "ped_green": 0.93})[0]
    assert not judge({"ped_red": 0.95, "ped_green": 0.89})[0]
    passed, lines = judge({"ped_red": 0.95})
    assert not passed and "없음" in lines[1]


def test_project_dir_is_absolute_so_results_stay_under_models():
    path = Path(project_dir({"project": "models/d2_runs"}))
    assert path.is_absolute() and path.parts[-2:] == ("models", "d2_runs")


def test_at_conf_reads_recall_and_precision_from_curves():
    px = np.linspace(0, 1, 1000)
    metrics = SimpleNamespace(
        names={0: "ped_red", 1: "ped_green"},
        ap_class_index=[0, 1],
        box=SimpleNamespace(px=px, r_curve=np.vstack([1 - px, 1 - px / 2]), p_curve=np.vstack([px, px])),
    )
    values = at_conf(metrics, 0.25)
    assert values["ped_red"]["recall"] == pytest.approx(0.75, abs=1e-3)
    assert values["ped_green"]["recall"] == pytest.approx(0.875, abs=1e-3)
    assert values["ped_red"]["precision"] == pytest.approx(0.25, abs=1e-3)


def test_repo_config_sets_judge_conf_and_signal_classes_only():
    config = load_config(ROOT / "configs" / "d2_train.yaml")
    assert config["judge_conf"] == 0.25
    assert config["classes"] == [0, 1, 2, 3]  # 점자블록(#14 범위 제외)은 학습하지 않는다
