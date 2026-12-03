"""Command line front end for the read-only query layer: `python -m acd <command> <file.ACD> ...`.

The first run on a project builds a cached database in a folder next to the ACD (`<stem>/`, or --project-dir) and
later runs reuse it until the ACD changes. The ACD file itself is never written.
"""
import argparse
import json
import sys
from typing import List, Optional

from acd.l5x.project_db import open_project_db


def _emit(value, as_json: bool, lines: Optional[List[str]] = None) -> None:
    if as_json:
        print(json.dumps(value, indent=2, default=lambda o: o._asdict() if hasattr(o, "_asdict") else str(o)))
    else:
        for line in lines or []:
            print(line)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m acd", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, *arguments):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("acd", help="path to the .ACD file")
        for flags, kwargs in arguments:
            p.add_argument(*flags, **kwargs)
        p.add_argument("--project-dir", help="where to keep the cached database (default: next to the ACD)")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    command("summary", "counts and names for a first look")
    command("describe", "the description of one or more operands",
            (["operands"], {"nargs": "+", "help": "e.g. MyModule:0:I.Data.3"}),
            (["--program"], {"help": "program scope for program tags"}),
            (["--single-line"], {"action": "store_true", "help": "collapse line breaks"}))
    command("comments", "every operand comment, optionally filtered by prefix",
            (["prefix"], {"nargs": "?", "help": "operand prefix, e.g. MyModule:0:I"}),
            (["--program"], {"help": "only this program's tags"}),
            (["--single-line"], {"action": "store_true"}))
    command("xref", "who uses an operand, with instruction type",
            (["operand"], {}),
            (["--program"], {"help": "limit to one program (AOI:<name> for an AOI)"}),
            (["--exact"], {"action": "store_true", "help": "do not include members of the operand"}),
            (["--no-aliases"], {"action": "store_true", "help": "do not follow alias tags"}))
    command("modules", "module names")
    command("module-tags", "tags generated for a module", (["module"], {}))
    command("rungs", "the rungs of a routine, with comments",
            (["routine"], {}), (["--program"], {}), (["--aoi"], {}))
    command("tasks", "tasks and their scheduled programs")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    db = open_project_db(args.acd, project_dir=args.project_dir)
    try:
        return _run(db, args)
    except (KeyError, ValueError) as e:
        print("error: %s" % (e.args[0] if e.args else e), file=sys.stderr)
        return 2
    finally:
        db.close()


def _run(db, args) -> int:
    if args.command == "summary":
        s = db.summary()
        _emit(s, args.json, ["%s: %s" % (k, ", ".join(v) if isinstance(v, list) else v) for k, v in s.items()])
    elif args.command == "describe":
        result = {op: db.describe(op, args.program, args.single_line) for op in args.operands}
        _emit(result, args.json, ["%s\t%s" % (op, text if text is not None else "(no description)")
                                  for op, text in result.items()])
    elif args.command == "comments":
        result = db.operand_comments(args.prefix, args.program, args.single_line)
        _emit(result, args.json, ["%s\t%s" % (op, text) for op, text in result.items()])
    elif args.command == "xref":
        refs = db.xref(args.operand, args.program, not args.exact, not args.no_aliases)
        lines = ["%s/%s rung %s\t%s\t%s%s" % (r.program, r.routine, r.rung, r.instruction, r.operand,
                                              "  (via alias %s)" % r.via_alias if r.via_alias else "")
                 for r in refs]
        _emit([r._asdict() for r in refs], args.json, lines + ["%d reference(s)" % len(refs)])
    elif args.command == "modules":
        names = db.module_names()
        _emit(names, args.json, names)
    elif args.command == "module-tags":
        tags = db.module_tags(args.module)
        _emit(tags, args.json, ["%s\t%s\t%s%s" % (t.name, t.data_type, t.tag_type,
                                                  "\t-> " + t.target if t.target else "") for t in tags])
    elif args.command == "rungs":
        rungs = db.rungs(args.routine, args.program, args.aoi)
        lines = []
        for r in rungs:
            if r.comment:
                lines.append("// %s" % " ".join(r.comment.split()))
            lines.append("%d: %s" % (r.rung_index, r.text))
        _emit([{"rung": r.rung_index, "comment": r.comment, "text": r.text} for r in rungs], args.json, lines)
    elif args.command == "tasks":
        tasks = db.tasks()
        _emit(tasks, args.json, ["%s\t%s\trate=%s\tpriority=%s\t%s%s" % (
            t.name, t.type, t.rate, t.priority, ", ".join(t.programs), "\t(inhibited)" if t.inhibited else "")
            for t in tasks])
    return 0


if __name__ == "__main__":
    sys.exit(main())
