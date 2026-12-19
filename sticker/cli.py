import argparse
from contextlib import redirect_stdout
import json
import sys
from pathlib import Path

import yaml
from PIL import Image

from sticker.pipeline.workflow import (
    builtin_names, checkout_version, create_version, extend, format_pack_review,
    format_status, format_versions, initialize, inspect_project, list_projects,
    list_versions, project, retry, review_pack_project, run, save_version,
    select_master_candidate,
)


def main(argv=None) -> int:
    styles_hint = "、".join(builtin_names("styles"))
    packs_hint = "、".join(builtin_names("packs"))
    parser = argparse.ArgumentParser(description="从人物立绘批量制作表情贴纸")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="新建项目，分析立绘并准备母图")
    generate.add_argument("source", type=Path)
    generate.add_argument("--name", required=True)
    generate.add_argument("--master", type=Path, help="已有透明底母图")
    generate.add_argument("--master-candidates", type=int, default=1, help="生成候选母图数量（1 至 4）并由 AI 自动选优")
    generate.add_argument("--auto-approve-master", action="store_true", help="母图评分达标时自动确认并继续生成表情")
    generate.add_argument("--style", default="chibi", help=f"内置风格（{styles_hint}）或 YAML 路径")
    generate.add_argument("--pack", default="daily", help=f"内置清单（{packs_hint}）或 YAML 路径")
    generate.add_argument("--count", type=int, default=4, help="动作清单前 N 项，默认 4")
    generate.add_argument("--layout", choices=["grid", "single"], default="grid")
    generate.add_argument("--review", choices=["ai", "local"], default="ai")
    generate.add_argument("--pack-review", action="store_true", help="全部单批通过后自动执行整套一致性 AI 复核")
    select_m = commands.add_parser("select-master", help="在确认阶段切换候选母图或替换为外部透明母图")
    select_m.add_argument("name")
    select_m.add_argument("candidate", nargs="?", help="候选母图编号（如 02）")
    select_m.add_argument("--file", type=Path, help="替换为指定透明母图 PNG 文件")
    select_m.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    resume = commands.add_parser("resume", help="从当前阶段继续")
    resume.add_argument("name")
    resume.add_argument("--approve-master", action="store_true", help="确认母图并生成四宫格")
    resume.add_argument("--review", choices=["ai", "local"], help="确认母图时选择审核模式")
    resume.add_argument("--pack-review", action="store_true", default=None,
                        help="确认母图时开启整套一致性 AI 复核")
    export = commands.add_parser("export", help="仅从本地切片重新排版")
    export.add_argument("name")
    export.add_argument("--size", type=int, default=512, help="边长 128 至 1024 像素")
    append = commands.add_parser("append", help="补齐清单里尚未生成的编号")
    append.add_argument("name")
    append.add_argument("--pack", required=True, help=f"内置清单（{packs_hint}）或 YAML 路径")
    append.add_argument("--on-conflict", choices=["error", "skip", "renumber"], default="error",
                        help="编号已被其他动作占用时的处理策略")
    append.add_argument("--pack-review", action="store_true", help="追加完成后执行整套一致性 AI 复核")
    create = commands.add_parser("create", help="按描述新增一张表情")
    create.add_argument("name")
    create.add_argument("description")
    create.add_argument("--text", help="本地配字，默认使用动作描述")
    create.add_argument("--id", dest="action_id", help="指定三位数字编号；默认自动避开模板保留编号")
    redraw = commands.add_parser("retry", help="单张重画指定编号")
    redraw.add_argument("name")
    redraw.add_argument("--ids", required=True, help="多个编号用逗号分隔")
    redraw.add_argument("--reason", default="", help="给绘图模型的修改建议")
    review_pack = commands.add_parser("review-pack", help="对已完成项目执行跨批次整套一致性 AI 复核")
    review_pack.add_argument("name")
    review_pack.add_argument("--auto-retry", action="store_true", help="若发现脱节编号则自动触发单张重画与再复核")
    review_pack.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    status = commands.add_parser("status", help="查看项目当前进度与下一步建议")
    status.add_argument("name", nargs="?", help="项目名；省略时列出全部项目")
    status.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    version = commands.add_parser("version", help="角色多版本管理（归档、派生新风格/新母图、切换版本）")
    vsubs = version.add_subparsers(dest="version_cmd", required=True)
    vlist = vsubs.add_parser("list", help="列出项目所有版本")
    vlist.add_argument("name")
    vlist.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    vsave = vsubs.add_parser("save", help="将当前工作区保存为版本快照")
    vsave.add_argument("name")
    vsave.add_argument("--tag", help="版本标签（默认使用当前激活版本名）")
    vsave.add_argument("--note", default="", help="版本备注")
    vsave.add_argument("--overwrite", action="store_true", help="覆盖同名快照")
    vsave.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    vcreate = vsubs.add_parser("create", help="复用角色档案派生新版本（自动归档当前版本）")
    vcreate.add_argument("name")
    vcreate.add_argument("--tag", help="新版本标签（默认自动递增 v2、v3…）")
    vcreate.add_argument("--style", help=f"切换风格（{styles_hint} 或 YAML 路径）")
    vcreate.add_argument("--pack", help=f"更换动作清单（{packs_hint} 或 YAML 路径）")
    vcreate.add_argument("--count", type=int, help="截取前 N 项动作")
    vcreate.add_argument("--master", type=Path, help="为新版本直接指定外部透明母图")
    vcreate.add_argument("--master-candidates", type=int, default=1, help="生成候选母图数量（1 至 4）")
    vcreate.add_argument("--auto-approve-master", action="store_true", help="母图评分达标时自动确认继续")
    vcreate.add_argument("--layout", choices=["grid", "single"])
    vcreate.add_argument("--review", choices=["ai", "local"])
    vcreate.add_argument("--pack-review", action="store_true", default=None)
    vcreate.add_argument("--keep-captions", action="store_true", help="更换动作清单时保留同编号已有配字")
    vcreate.add_argument("--note", default="", help="新版本备注")
    vcreate.add_argument("--prepare-only", action="store_true", help="仅初始化版本状态，暂不调用模型生成母图")
    vcheckout = vsubs.add_parser("checkout", help="切换到已归档的版本（自动保存当前版本）")
    vcheckout.add_argument("name")
    vcheckout.add_argument("tag")
    vcheckout.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    web = commands.add_parser("web", help="启动本地网页管理界面（默认仅监听 127.0.0.1）")
    web.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    web.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    web.add_argument("--allow-remote", action="store_true", help="显式允许监听非本机回环地址")
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            run(initialize(args.source, args.name, args.style, args.pack, args.master,
                           args.count, args.layout, args.review, args.pack_review,
                           args.master_candidates, args.auto_approve_master))
        elif args.command == "select-master":
            res = select_master_candidate(project(args.name), candidate=args.candidate, file=args.file)
            print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json
                  else f"已为 {args.name} 选用母图 {res['selected']}（SHA256: {res['master_sha256'][:12]}…）")
        elif args.command == "resume":
            if (args.review or args.pack_review) and not args.approve_master:
                parser.error("--review 和 --pack-review 只能在确认母图时设置")
            run(project(args.name), approve=args.approve_master, review=args.review,
                pack_review=args.pack_review)
        elif args.command == "append":
            extend(project(args.name), pack=args.pack, on_conflict=args.on_conflict,
                   pack_review=args.pack_review)
        elif args.command == "create":
            extend(project(args.name), description=args.description, text=args.text,
                   action_id=args.action_id)
        elif args.command == "retry":
            retry(project(args.name), args.ids, args.reason)
        elif args.command == "review-pack":
            with redirect_stdout(sys.stderr if args.as_json else sys.stdout):
                report = review_pack_project(project(args.name), auto_retry=args.auto_retry)
            print(json.dumps(report, ensure_ascii=False, indent=2) if args.as_json
                  else format_pack_review(args.name, report))
        elif args.command == "status":
            info = inspect_project(project(args.name)) if args.name is not None else list_projects()
            print(json.dumps(info, ensure_ascii=False, indent=2) if args.as_json else format_status(info))
        elif args.command == "version":
            root = project(args.name)
            if args.version_cmd == "list":
                items = list_versions(root)
                print(json.dumps(items, ensure_ascii=False, indent=2) if args.as_json
                      else format_versions(args.name, items))
            elif args.version_cmd == "save":
                manifest = save_version(root, tag=args.tag, note=args.note, overwrite=args.overwrite)
                print(json.dumps(manifest, ensure_ascii=False, indent=2) if args.as_json
                      else f"已保存版本 {manifest['tag']}（{manifest['accepted']}/{manifest['total']}）")
            elif args.version_cmd == "create":
                info = create_version(
                    root, tag=args.tag, style_name=args.style, pack=args.pack, count=args.count,
                    master=args.master, master_candidates=args.master_candidates,
                    auto_approve_master=args.auto_approve_master, layout=args.layout,
                    review=args.review, pack_review=args.pack_review,
                    keep_captions=args.keep_captions, note=args.note,
                    start_run=not args.prepare_only,
                )
                if not args.prepare_only and info["stage"] not in ("confirm", "complete"):
                    print(format_status(info))
                elif args.prepare_only:
                    print(f"已创建版本 {info['version']}（待运行 uv run sticker resume {args.name}）")
            else:
                info = checkout_version(root, args.tag)
                print(json.dumps(info, ensure_ascii=False, indent=2) if args.as_json
                      else f"已切换到版本 {info['version']}（阶段：{info['stage']}，风格：{info['style']}）")
        elif args.command == "web":
            from sticker.web import serve
            serve(host=args.host, port=args.port, allow_remote=args.allow_remote)
        else:
            if not 128 <= args.size <= 1024:
                parser.error("--size 需在 128 至 1024 之间")
            run(project(args.name), size=args.size)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError,
            Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
