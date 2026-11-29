"""합성 zip·가짜 사진 파일로 D2 학습셋 조립을 검증한다 (#13). 실제 사진은 쓰지 않는다."""

import zipfile
from pathlib import Path

import pytest

from tools.build_dataset import CLASS_NAMES, DatasetError, build_dataset, resolve_clip, split_stem

TALKV = "_talkv_dJMcaBvL4Yx_R8kVT9kTEKRm7H5VK7YfMk_talkv_high"


def make_zip(path: Path, labels: dict[str, str], names=CLASS_NAMES, folder: str = "obj_train_data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("obj.names", "\n".join(names) + "\n")
        archive.writestr("obj.data", "classes = 6\n")
        archive.writestr("train.txt", "".join(f"data/obj_train_data/{stem}.jpg\n" for stem in labels))
        for stem, text in labels.items():
            archive.writestr(f"{folder}/{stem}.txt", text)
    return path


def make_frames(root: Path, clips: dict[str, int]) -> Path:
    for clip, count in clips.items():
        folder = root / clip
        folder.mkdir(parents=True)
        for index in range(1, count + 1):
            (folder / f"{index:06d}.jpg").write_bytes(b"not-a-real-image")
    return root


@pytest.fixture
def world(tmp_path: Path):
    make_frames(tmp_path / "frames", {"IMG_1": 6, "IMG_2": 6, "IMG_3": 6, TALKV: 6, "IMG_9": 3})
    (tmp_path / "frames" / "_reject" / "IMG_1").mkdir(parents=True)
    box = "0 0.5 0.5 0.1 0.2\n"
    make_zip(
        tmp_path / "labels" / "지성" / "task1.zip",
        {"IMG_1_000001": box, "IMG_1_000004": "", f"{TALKV}_000001": "1 0.4 0.4 0.1 0.3\n"},
    )
    make_zip(
        tmp_path / "labels" / "재원" / "a.zip",
        {"IMG_2_000001": "3 0.5 0.5 0.2 0.1\n", "IMG_3_000002": box + "5 0.5 0.9 0.3 0.1\n", "IMG_9_000001": box},
    )
    clips = tmp_path / "clips.csv"
    clips.write_text("clip_id,place\nIMG_1,A\nIMG_2,C\nIMG_3,B\nBvL4Yx,A\nIMG_9,D\n", encoding="utf-8")
    return tmp_path


def run(world: Path, **kwargs):
    options = {"test_places": ["B"], "val_places": ["C"], "exclude": ["IMG_9"]} | kwargs
    return build_dataset(world / "labels", world / "frames", world / "clips.csv", world / "out", **options)


def test_split_stem_keeps_underscores_in_clip_id():
    assert split_stem("IMG_6968_000001") == ("IMG_6968", "000001")
    assert split_stem(f"{TALKV}_000055") == (TALKV, "000055")
    assert split_stem("000001") is None


def test_resolve_clip_accepts_full_folder_or_six_letter_code():
    folders = {TALKV, "IMG_6968"}
    assert resolve_clip(TALKV, folders) == TALKV
    assert resolve_clip("BvL4Yx", folders) == TALKV
    assert resolve_clip("zzzzzz", folders) is None


def test_builds_place_split_with_empty_frames_and_data_yaml(world: Path):
    summary = run(world, repo_labels=world / "repo" / "labels", splits_dir=world / "repo" / "splits")
    out = world / "out"
    assert summary.images == {"train": 3, "val": 1, "test": 1}
    assert summary.empty["train"] == 1
    assert summary.places == {"train": ["A"], "val": ["C"], "test": ["B"]}
    assert (out / "images" / "test" / "IMG_3_000002.jpg").is_file()
    assert (out / "labels" / "train" / "IMG_1_000004.txt").read_text(encoding="utf-8") == ""
    assert summary.boxes["test"]["paving_dot"] == 1
    data = (out / "data.yaml").read_text(encoding="utf-8")
    assert "train: images/train" in data and "  0: ped_red" in data and "  5: paving_dot" in data
    assert (world / "repo" / "splits" / "test.txt").read_text(encoding="utf-8") == "IMG_3_000002\n"
    assert len(list((world / "repo" / "labels").glob("*.txt"))) == 5
    assert summary.excluded_files == 1
    assert (out / "test_B.txt").read_text(encoding="utf-8").strip().endswith("images/test/IMG_3_000002.jpg")
    assert not list(out.rglob("IMG_9_*"))


def test_no_clip_appears_in_two_splits(world: Path):
    summary = run(world)
    clips = [set(summary.clips[split]) for split in ("train", "val", "test")]
    assert not (clips[0] & clips[1] or clips[0] & clips[2] or clips[1] & clips[2])


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ({"IMG_1_000001": "7 0.5 0.5 0.1 0.1\n"}, "클래스 번호 7"),
        ({"IMG_1_000001": "0 1.5 0.5 0.1 0.1\n"}, "좌표가 0~1 밖"),
        ({"IMG_1_000099": ""}, "사진이 없음"),
        ({"000001": ""}, "클립ID 가 없음"),
        ({"IMG_7_000001": ""}, "사진 폴더가 없음"),
        ({"IMG_2_000001": ""}, "같은 프레임 라벨이 두 번"),
    ],
)
def test_reports_problems_and_writes_nothing(world: Path, labels, message):
    make_zip(world / "labels" / "시준" / "bad.zip", labels)
    with pytest.raises(DatasetError, match=message):
        run(world)
    assert not (world / "out").exists()


def test_rejects_wrong_class_order(world: Path):
    make_zip(world / "labels" / "시준" / "bad.zip", {"IMG_2_000004": ""}, names=CLASS_NAMES[::-1])
    with pytest.raises(DatasetError, match="클래스 순서가 다름"):
        run(world)


def test_requires_every_clip_to_have_a_place(world: Path):
    (world / "clips.csv").write_text("clip_id,place\nIMG_1,A\nIMG_2,C\nIMG_3,B\nIMG_9,D\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="장소가 없음"):
        run(world)


def test_rejects_overlapping_or_missing_places(world: Path):
    with pytest.raises(DatasetError, match="겹침"):
        run(world, test_places=["B"], val_places=["B"])
    with pytest.raises(DatasetError, match="없는 장소"):
        run(world, test_places=["B", "Z"])


def test_accepts_clip_folder_with_bare_frame_numbers(world: Path):
    """공지 전 형식(obj_train_data/<클립ID>/000004.txt)도 클립 폴더 이름으로 짝짓는다."""
    make_zip(world / "labels" / "재원" / "old.zip", {"000004": "3 0.5 0.5 0.2 0.1\n"}, folder="obj_train_data/IMG_2")
    summary = run(world)
    assert (world / "out" / "images" / "val" / "IMG_2_000004.jpg").is_file()
    assert summary.boxes["val"]["car_signal"] == 2


def test_reject_folder_is_ignored_but_talkv_folders_are_used(world: Path):
    (world / "frames" / "_reject" / "IMG_1" / "000002.jpg").write_bytes(b"x")
    summary = run(world)
    assert TALKV in summary.clips["train"]
    assert "_reject" not in {clip for clips in summary.clips.values() for clip in clips}


def test_refuses_non_empty_output(world: Path):
    (world / "out").mkdir()
    (world / "out" / "old.txt").write_text("x", encoding="utf-8")
    with pytest.raises(DatasetError, match="비어 있지 않음"):
        run(world)
