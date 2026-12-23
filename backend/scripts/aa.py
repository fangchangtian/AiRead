
import json
import zlib
import struct
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent

VERSION_ID = (
    "891d6ba22fa35d27197b277898364348c4b8b482faeb1b9a85bfa996c404242e"
)

INDEX_ID = (
    "64456bf2ce0ffafcb15746fc4d569f1c315877f1300a0a5738bcdb15b06c70b7"
)

RECIPE = (
    "source-paragraph-v2/900/dashscope-text-embedding-v3-1024"
)


# 1. 解析 PostgreSQL COPY 二进制文件
def read_copy(path):
    with path.open("rb") as f:
        def read_exact(size):
            data = f.read(size)
            if len(data) != size:
                raise ValueError("导出文件不完整")
            return data

        if read_exact(11) != b"PGCOPY\n\xff\r\n\x00":
            raise ValueError("无效的 COPY 文件")

        flags, extra = struct.unpack(">II", read_exact(8))
        read_exact(extra)

        while True:
            count = struct.unpack(">h", read_exact(2))[0]

            if count == -1:
                break

            if count != 1:
                raise ValueError("字段数量异常")

            size = struct.unpack(">i", read_exact(4))[0]

            if size < 0:
                raise ValueError("字段为空")

            yield read_exact(size)


# 2. 加载原始文档和切片索引
bodies = list(read_copy(ROOT / "body.bin"))

if len(bodies) != 1:
    raise ValueError("未找到唯一的文档原文")

body = bodies[0].decode("utf-8")
blob = b"".join(read_copy(ROOT / "index.bin"))


# 3. 校验索引完整性
digest = hashlib.sha256(
    VERSION_ID.encode() + RECIPE.encode() + blob
).hexdigest()

if digest != INDEX_ID:
    raise ValueError("索引校验失败，数据可能不完整")


# 4. 复用项目的分批解压逻辑
def rows(blob):
    offset = 0

    while offset < len(blob):
        size = int.from_bytes(
            blob[offset:offset + 4], "big"
        )
        offset += 4

        yield from json.loads(
            zlib.decompress(
                blob[offset:offset + size]
            )
        )

        offset += size


# 5. 还原并导出原始切片
count = 0

with (
    (ROOT / "chunks.txt").open(
        "w", encoding="utf-8"
    ) as txt,
    (ROOT / "chunks.jsonl").open(
        "w", encoding="utf-8"
    ) as jsonl,
):
    for count, (a, b, vector, norm) in enumerate(
        rows(blob), start=1
    ):
        if not 0 <= a <= b <= len(body):
            raise ValueError("切片偏移量异常")

        text = body[a:b]

        # TXT：方便人工阅读
        txt.write(
            f"{'=' * 50}\n"
            f"Chunk {count:05d}\n"
            f"起始位置：{a}\n"
            f"结束位置：{b}\n"
            f"字符数量：{len(text)}\n"
            f"{'=' * 50}\n\n"
            f"{text}\n\n"
        )

        # JSONL：方便程序处理
        record = {
            "chunk_id": count,
            "start": a,
            "end": b,
            "char_count": len(text),
            "text": text,
        }

        jsonl.write(
            json.dumps(record, ensure_ascii=False)
            + "\n"
        )

print(f"导出完成，共 {count} 个切片")
print("已生成 chunks.txt 和 chunks.jsonl")
