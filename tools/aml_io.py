"""C 端：生成 I/O 候选、导入已确认信号、验证独立仿真接口。"""

import argparse
import json
import sys
from pathlib import Path
from xml.etree.ElementTree import ParseError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent.aml_io import propose, publish, read_review, suggest_tags


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["draft", "simulate", "write"])
    parser.add_argument("aml", type=Path, help="C 端原始装配 AML")
    parser.add_argument("main_dae", type=Path, help="A、B 的 Main.dae")
    parser.add_argument("-o", "--output", required=True, type=Path, help="新草稿文件或新输出目录")
    parser.add_argument("--robot-mode", choices=["job", "axis"], default="job")
    parser.add_argument("--tags", type=Path, help="PLC 导出表，UTF-8 CSV 或 XLSX")
    parser.add_argument("--review", type=Path, help="逐点核对的 JSON 或 Excel 核对表")
    parser.add_argument(
        "--assist",
        action="store_true",
        help="让项目配置的模型根据候选与导出表建议变量配对，会发送这两类数据",
    )
    args = parser.parse_args()
    if (args.action == "write") != bool(args.review):
        parser.error("write 需要 --review，其他操作直接从原始装配生成")
    if args.assist and not (args.action == "draft" and args.tags):
        parser.error("--assist 仅用于带 --tags 的 draft")
    try:
        if args.action == "draft":
            data = propose(args.aml, args.main_dae, args.robot_mode, args.tags)
            if args.assist:
                from agent.client import BigModelClient
                from agent.config import MODEL, get_api_key

                if not get_api_key():
                    parser.error("项目尚未配置模型密钥")
                suggest_tags(data, BigModelClient(get_api_key()), MODEL)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            print(f"候选 {len(data['points'])} 条，全部待确认。")
        else:
            reviewed = (
                read_review(args.review, args.aml, args.main_dae, args.tags) if args.review else None
            )
            data = publish(
                args.aml,
                args.main_dae,
                args.output,
                review=reviewed,
                simulate=args.action == "simulate",
                robot_mode=args.robot_mode,
                tags=args.tags,
            )
            print(f"{data['mode']}，回读 {len(data['points'])} 个信号、{data['links']} 条装配连接。")
        for note in data["notes"]:
            print(note)
    except (ValueError, OSError, KeyError, TypeError, ImportError, ParseError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
