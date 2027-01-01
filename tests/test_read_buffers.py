import asyncio
from unittest.mock import AsyncMock

import pytest

from aiofile import LineReader, Reader


async def test_binary_line_fragments(aio_file_maker, tmp_path):
    path = tmp_path / "binary"
    data = b"one\n\ntwo\x00\nlast"
    path.write_bytes(data)
    async with aio_file_maker(path, "rb") as afp:
        reader = LineReader(afp, chunk_size=7)
        assert [line async for line in reader] == data.splitlines(keepends=True)
        assert await reader.readline() == b""


async def test_utf8_boundaries(async_open, tmp_path):
    path = tmp_path / "unicode"
    text = "aé中🌍💾"
    data = text.encode()
    path.write_bytes(data)
    async with async_open(path) as fp:
        for limit in range(1, len(data) + 1):
            reader = Reader(fp.file, chunk_size=limit)
            result = await reader.read_chunk()
            assert isinstance(result, str)
            assert len(result[:-1].encode()) < limit <= len(result.encode())
            assert text.startswith(result)
            async for chunk in reader:
                assert isinstance(chunk, str)
                result += chunk
            assert result == text
        assert await fp.read(3) == "aé中"
        assert fp.tell() == len("aé中".encode())


async def test_utf16_read_position(async_open, tmp_path):
    path = tmp_path / "utf16"
    text = "A中BC\U00010400"
    path.write_bytes(text.encode("utf-16-le"))
    async with async_open(path, encoding="utf-16-le") as fp:
        assert await fp.read(3) == text[:3]
        assert fp.tell() == 6
        assert await fp.iter_chunked(-1).read_chunk() == text[3:]
        assert fp.tell() == 6
        assert await fp.read(10) == text[3:]
        assert fp.tell() == path.stat().st_size


async def test_truncated_utf16(async_open, tmp_path):
    path = tmp_path / "truncated"
    path.write_bytes(b"A\x00\x3d\xd8")
    async with async_open(path, encoding="utf-16-le") as fp:
        assert await fp.read(1) == "A"
        with pytest.raises(UnicodeDecodeError):
            await fp.read(1)
        assert fp.tell() == 2


@pytest.mark.parametrize("mode", ["r", "rb"])
async def test_readline_buffer(async_open, tmp_path, mode, monkeypatch):
    path = tmp_path / "lines"
    text = "é🌍\nnext\nlast"
    path.write_bytes(text.encode())
    data = text if mode == "r" else text.encode()
    lines = data.splitlines(keepends=True)
    async with async_open(path, mode) as fp:
        read = AsyncMock(wraps=fp.file.read_bytes)
        monkeypatch.setattr(fp.file, "read_bytes", read)
        assert await fp.readline() == lines[0]
        assert fp.tell() == len("é🌍\n".encode())
        assert await fp.readline() == lines[1]
        assert read.await_count == 1
        assert await fp.readline() == lines[2]
        assert not await fp.readline()
        assert not await fp.readline(1)
        assert fp.tell() == path.stat().st_size
        fp.seek(0)
        assert await fp.readline() == lines[0]
        assert await fp.read(1) == lines[1][:1]
        assert await fp.readline() == lines[1][1:]
        fp.seek(0)
        assert await fp.readline() == lines[0]
        assert await fp.readline(2) == lines[1][:2]
        assert await fp.readline() == lines[1][2:]


async def test_write_after_readline(async_open, tmp_path):
    path = tmp_path / "lines"
    path.write_bytes(b"abc\n123\nlast")
    async with async_open(path, "r+b") as fp:
        assert await fp.readline() == b"abc\n"
        await fp.write(b"x")
        assert await fp.readline() == b"23\n"
        fp.seek(0)
        assert await fp.readline() == b"abc\n"
        fp.seek(0)
        assert await fp.readline() == b"abc\n"


@pytest.mark.parametrize("sep", ["\n", "<>"])
async def test_line_reader_chunks(aio_file_maker, tmp_path, sep):
    path = tmp_path / "split"
    lines = ["中🌍" + sep, sep, "last"]
    path.write_bytes("".join(lines).encode())
    async with aio_file_maker(path) as afp:
        reader = LineReader(afp, chunk_size=1, line_sep=sep)
        assert [line async for line in reader] == lines


async def test_utf8_read_count(async_open, tmp_path, monkeypatch):
    path = tmp_path / "utf8"
    text = "🌍" * 1024
    path.write_bytes(text.encode() + b"\xff")
    async with async_open(path) as fp:
        read = AsyncMock(wraps=fp.file.read_bytes)
        monkeypatch.setattr(fp.file, "read_bytes", read)
        assert await Reader(fp.file, chunk_size=1).read_chunk() == "🌍"
        assert read.await_count == 1
        read.reset_mock()
        assert await fp.read(len(text)) == text
        assert read.await_count == 4
        with pytest.raises(UnicodeDecodeError):
            await fp.read(1)
        assert fp.tell() == len(text.encode())


async def test_truncated_utf8(async_open, tmp_path):
    path = tmp_path / "invalid"
    path.write_bytes(b"ok\n\xf0\x9f")
    async with async_open(path) as fp:
        assert await fp.readline() == "ok\n"
        for _ in range(2):
            with pytest.raises(UnicodeDecodeError):
                await fp.readline()
            assert fp.tell() == 3
        with pytest.raises(UnicodeDecodeError):
            await fp.read(1)


async def test_parallel_readline(aio_file_maker, tmp_path):
    path = tmp_path / "lines"
    path.write_bytes(b"abc\nd\ne\nf\n")
    async with aio_file_maker(path, "rb") as afp:
        reader = LineReader(afp, chunk_size=3)
        lines = await asyncio.gather(*(reader.readline() for _ in range(4)))
        assert lines == [b"abc\n", b"d\n", b"e\n", b"f\n"]
