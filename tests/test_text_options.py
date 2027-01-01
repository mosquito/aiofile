import os

import pytest

from aiofile import AIOFile, LineReader, Reader, Writer


NEWLINES = (None, "", "\n", "\r", "\r\n")


@pytest.mark.parametrize("newline", NEWLINES)
async def test_text_newlines(async_open, tmp_path, newline):
    path = tmp_path / "lines"
    text = "a\r\nb\rc\n\r\nlast\r"
    path.write_bytes(text.encode())
    async with async_open(path, newline=newline) as fp:
        with path.open(encoding="utf-8", newline=newline) as ref:
            assert await fp.read() == ref.read()
            fp.seek(0)
            ref.seek(0)
            assert [line async for line in fp] == ref.readlines()
            for size in (1, 2, -1):
                fp.seek(0)
                ref.seek(0)
                while expected := ref.readline(size):
                    assert await fp.readline(size) == expected
                assert not await fp.readline()
                assert fp.tell() == path.stat().st_size


@pytest.mark.parametrize("newline", NEWLINES)
async def test_split_newlines(aio_file_maker, tmp_path, newline):
    path = tmp_path / "split"
    path.write_bytes("é\r\n中\rabc\nend\r".encode())
    async with aio_file_maker(path, newline=newline) as afp:
        with path.open(encoding="utf-8", newline=newline) as ref:
            lines = LineReader(afp, chunk_size=1)
            assert [line async for line in lines] == ref.readlines()
            ref.seek(0)
            assert await afp.read() == ref.read()
            chunks = Reader(afp, chunk_size=1)
            assert "".join([str(s) async for s in chunks]) == await afp.read()


@pytest.mark.parametrize("newline", NEWLINES)
async def test_text_write(async_open, tmp_path, newline):
    path = tmp_path / "out"
    sep = os.linesep if newline is None else newline or "\n"
    expected = ("?" + sep).encode()
    async with async_open(
        path, "w", encoding="ascii", errors="replace", newline=newline,
    ) as fp:
        assert await fp.write("é\n") == len(expected)
        assert fp.tell() == len(expected)
        await fp.file.write("é\n", offset=len(expected))
        await Writer(fp.file, offset=len(expected) * 2)("é\n")
    assert path.read_bytes() == expected * 3


@pytest.mark.parametrize("errors", ["ignore", "replace", "surrogateescape"])
async def test_decode_errors(async_open, tmp_path, errors):
    path = tmp_path / "invalid"
    data = b"\xffx\r\n\xe4\xb8\xad\n\xf0\x9f"
    path.write_bytes(data)
    expected = data.decode(errors=errors).replace("\r\n", "\n")
    async with async_open(path, errors=errors, newline=None) as fp:
        assert await fp.read() == expected
        fp.seek(0)
        assert await fp.readline() == expected.splitlines(keepends=True)[0]
        assert fp.tell() == 4
        assert await fp.read(1) == "中"
        assert fp.tell() == 7
        assert await fp.read() == expected.split("中")[1]
        assert fp.tell() == len(data)
        assert [line async for line in fp] == expected.splitlines(keepends=True)
        chunks = Reader(fp.file, chunk_size=1)
        assert "".join([str(s) async for s in chunks]) == expected


async def test_read_across_cr(async_open, tmp_path):
    path = tmp_path / "cr"
    path.write_bytes(b"a\rb\r\nc")
    async with async_open(path, newline=None) as fp:
        assert await fp.read(2) == "a\n"
        assert fp.tell() == 2
        assert await fp.readline() == "b\n"
        assert fp.tell() == 5
        fp.seek(2)
        assert await fp.read() == "b\nc"


def test_invalid_text_options(tmp_path):
    path = tmp_path / "data"
    with pytest.raises(ValueError):
        AIOFile(path, newline="invalid")
    with pytest.raises(LookupError):
        AIOFile(path, errors="invalid")
    with pytest.raises(ValueError):
        AIOFile(path, "rb", newline="\n")
    with pytest.raises(ValueError):
        AIOFile(path, "wb", errors="strict")
