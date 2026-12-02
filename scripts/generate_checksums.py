"""为发布产物生成 SHA256SUMS。"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    """计算文件内容的 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    """写入 ``SHA256SUMS``，返回进程退出码。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path)
    parser.add_argument(
        "--extra",
        nargs="*",
        type=Path,
        default=[],
        help="额外加入校验文件的发布资产，例如安装脚本",
    )
    args = parser.parse_args(argv)

    artifacts = sorted(args.dist.glob("*.whl")) + sorted(args.dist.glob("*.tar.gz"))
    if not artifacts:
        print(f"{args.dist} 中没有 wheel 或源码归档", file=sys.stderr)
        return 1

    paths = artifacts + list(args.extra)
    seen: set[str] = set()
    lines: list[str] = []
    for path in paths:
        if not path.is_file():
            print(f"缺少发布资产：{path}", file=sys.stderr)
            return 1
        if path.name in seen:
            print(f"发布资产重名：{path.name}", file=sys.stderr)
            return 1
        seen.add(path.name)
        lines.append(f"{sha256(path)}  {path.name}")

    (args.dist / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写入 {args.dist / 'SHA256SUMS'}，共 {len(lines)} 项")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
