"""Unit tests for BlsZarrInfo (including O(1) lazy ZipStore size calculation)."""
from pathlib import Path

import brimfile as bls
import numpy as np
import pytest
import zarr

from brimview_widgets.bls_zarr_info import BlsZarrInfo, _get_store_total_size


def _create_sample_brim(path: Path, store_type: bls.StoreType) -> bls.File:
    f = bls.File.create(str(path), store_type=store_type)
    psd = np.arange(2 * 3 * 4 * 8, dtype=np.float32).reshape(2, 3, 4, 8)
    freq = np.linspace(5.0, 10.0, 8, dtype=np.float32)
    f.create_data_group(psd, freq, (1.0, 1.0, 1.0), name="sample_group")
    f.close()
    return bls.File(str(path), mode="r", store_type=store_type)


def test_size_widget_zarr_folder_reports_nonzero_bytes(tmp_path):
    bf = _create_sample_brim(tmp_path / "sample.brim.zarr", bls.StoreType.ZARR)
    try:
        widget = BlsZarrInfo(value=bf.get_data(0), active=True)
        md = widget._size_widget()
        assert "Reported file size:" in md.object
        assert "(= 0 bytes)" not in md.object
        assert _get_store_total_size(bf._file._store) > 0
    finally:
        bf.close()


def test_size_widget_zip_store_is_lazy_and_nonzero(tmp_path, monkeypatch):
    bf = _create_sample_brim(tmp_path / "sample.brim.zip", bls.StoreType.ZIP)
    try:
        widget = BlsZarrInfo(value=bf.get_data(0), active=True)
        store = bf._file._store

        async def forbid_get(*args, **kwargs):
            raise AssertionError("ZipStore size calculation must not read archive entry data")

        monkeypatch.setattr(store, "get", forbid_get)

        size = _get_store_total_size(store)
        assert size > 0

        md = widget._size_widget()
        assert f"(= {size} bytes)" in md.object
    finally:
        bf.close()


def test_get_store_total_size_uses_empty_root_prefix(monkeypatch):
    seen_prefixes = []

    class FakeStore:
        async def getsize_prefix(self, prefix: str) -> int:
            seen_prefixes.append(prefix)
            return 1234

    assert _get_store_total_size(FakeStore()) == 1234
    assert seen_prefixes == [""]


def test_get_store_total_size_works_with_memory_store():
    store = zarr.storage.MemoryStore()
    root = zarr.open_group(store=store, mode="w", zarr_format=3)
    root.create_array("arr", data=np.zeros((4, 4), dtype=np.float32))
    assert _get_store_total_size(store) > 0


@pytest.mark.parametrize(
    ("suffix", "store_type"),
    [(".brim.zarr", bls.StoreType.ZARR), (".brim.zip", bls.StoreType.ZIP)],
)
def test_info_and_tree_widgets_populate_only_when_active(tmp_path, suffix, store_type):
    bf = _create_sample_brim(tmp_path / f"sample{suffix}", store_type)
    try:
        widget = BlsZarrInfo(value=bf.get_data(0), active=False)
        assert widget.info_tabulator.value is None
        assert widget.tree.items == []

        widget.active = True
        assert widget.info_tabulator.value is not None
        assert not widget.info_tabulator.value.empty
        assert len(widget.tree.items) > 0
    finally:
        bf.close()
