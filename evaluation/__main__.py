"""python -m evaluation: import, run, report, compare."""

import argparse
import json
import sys


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] == 'web':
        from .web import main as web_main
        return web_main(arguments[1:])
    parser = argparse.ArgumentParser(description="Multi-agent memory and scenario evaluation")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser('web', help='Start the local streaming chat UI (web --help for options)')
    importer = commands.add_parser("import-midtest", help="Read instructor ZIP into a configurable suite")
    importer.add_argument("--zip", required=True)
    importer.add_argument("--out", required=True)
    prepare = commands.add_parser('prepare', help='Prepare arbitrary similar-format classroom tasks without executing them')
    prepare.add_argument('--zip')
    prepare.add_argument('--roles')
    prepare.add_argument('--task', action='append', default=[])
    prepare.add_argument('--input-dir')
    prepare.add_argument('--out', required=True)
    for name in ("run", "compare"):
        command = commands.add_parser(name)
        command.add_argument("--suite", required=True)
        command.add_argument("--out", default=f".evaluation/{'runs' if name == 'run' else 'comparisons'}")
        command.add_argument("--memory-root", default=".evaluation/memory")
        command.add_argument("--workspace-root", help="Short directory for isolated executable workspaces")
        command.add_argument("--env-file", help="Read a local ignored .env into worker environments only")
        command.add_argument("--human", choices=["interactive", "unattended", "file"], default="interactive")
        command.add_argument("--mode", choices=["live", "offline"], default="live")
        command.add_argument("--sandbox", choices=["docker", "local"], default="docker")
        command.add_argument("--judge", choices=["on", "off"], default="on")
        command.add_argument("--consolidate", choices=["on", "off"], default="on")
        command.add_argument('--profile', choices=['standard', 'classroom'], default='standard')
        command.add_argument('--network', choices=['on', 'off'])
        if name == "run":
            command.add_argument("--memory", choices=["on", "off"], default="on")
            command.add_argument("--parallel", action="store_true",
                                 help="Run all scenarios at once; needs --human unattended or file")
    reporter = commands.add_parser("report")
    reporter.add_argument("--run-dir", required=True)
    args = vars(parser.parse_args(argv))
    action = args.pop("command")
    try:
        if action == 'prepare':
            from .preparation import prepare_suite
            path = prepare_suite(**args)
        elif action == "import-midtest":
            from .importer import import_midtest
            path = import_midtest(args["zip"], args["out"])
        elif action == "report":
            from .report import generate_report
            report = generate_report(args["run_dir"])
            print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
            return 0
        else:
            from .runner import compare_suite, run_suite
            path = (run_suite if action == "run" else compare_suite)(args.pop("suite"), **args)
            print(path)
            if action == "run":
                report = json.loads((path / "report.json").read_text(encoding="utf-8"))
                # Exit 0 requires verified acceptance, not merely a non-crashing worker.
                goal = report["summary"]["goal"]
                return 0 if goal["assigned"] and goal["confirmed_completed"] == goal["assigned"] else 2
        print(path)
        return 0
    except (ValueError, TypeError, KeyError, OSError, json.JSONDecodeError) as error:
        print(f"Evaluation error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
