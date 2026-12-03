import pytest

from invoice_extractor.storage import LocalFileStorage


def test_saved_file_can_be_read_back(tmp_path):
    storage = LocalFileStorage(tmp_path)

    storage.save("tenant/doc.pdf", b"%PDF-1.7")

    with storage.local_path("tenant/doc.pdf") as path:
        assert path.read_bytes() == b"%PDF-1.7"
        assert path.is_relative_to(tmp_path)


def test_missing_file_raises(tmp_path):
    storage = LocalFileStorage(tmp_path)

    with pytest.raises(FileNotFoundError), storage.local_path("tenant/nothing.pdf"):
        pass


def test_delete_removes_the_file_and_ignores_missing_files(tmp_path):
    storage = LocalFileStorage(tmp_path)
    storage.save("tenant/doc.pdf", b"x")

    storage.delete("tenant/doc.pdf")
    storage.delete("tenant/doc.pdf")  # second time: no error

    assert not (tmp_path / "tenant" / "doc.pdf").exists()


@pytest.mark.parametrize(
    "key", ["../outside.pdf", "tenant/../../outside.pdf", "/etc/passwd", ""]
)
def test_keys_cannot_escape_the_root_folder(tmp_path, key):
    storage = LocalFileStorage(tmp_path / "root")

    with pytest.raises(ValueError):
        storage.save(key, b"x")
