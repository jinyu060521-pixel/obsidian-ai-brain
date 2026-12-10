from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .pipeline import Pipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="Universal → Markdown Pipeline",
        description="把第二大脑 Inbox 中的常见资料本地转换为可追溯 Markdown。",
    )
    parser.add_argument("--root", type=Path, required=True, help="第二大脑库根目录")
    parser.add_argument("--status", action="store_true", help="只查看 Inbox 状态")
    parser.add_argument("--dry-run", action="store_true", help="只列出将处理的文件")
    parser.add_argument("--no-ocr", action="store_true", help="本次关闭图片和扫描页 OCR")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出运行结果")
    parser.add_argument("files", nargs="*", help="可选：只处理 Inbox 内的指定相对路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        pipeline = Pipeline(args.root)
        if args.status:
            payload = pipeline.status()
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"Inbox：{payload['inbox']}")
                print(f"输出：{payload['output']}")
                print(f"已处理 {payload['processed']}，待处理 {payload['pending']}，已变化 {payload['changed']}")
                print(f"不支持 {len(payload['unsupported'])}")
                for item in payload["unsupported"]:
                    print(f"  - {item}")
            return 0
        report = pipeline.run(
            args.files or None,
            dry_run=args.dry_run,
            ocr_enabled=False if args.no_ocr else None,
        )
    except Exception as exc:
        print(f"无法启动转换：{exc}", file=sys.stderr)
        return 2
    payload = {
        "converted": report.converted,
        "skipped": report.skipped,
        "failed": report.failed,
        "unsupported": report.unsupported,
        "outputs": report.outputs,
        "failures": report.failures,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        verb = "将转换" if args.dry_run else "已转换"
        print(f"{verb} {report.converted} 个文件；跳过 {report.skipped}；失败 {report.failed}；不支持 {report.unsupported}。")
        for output in report.outputs:
            print(f"  ✓ {output}")
        for failure in report.failures:
            print(f"  ✗ {failure['source']}：{failure['error']}", file=sys.stderr)
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
