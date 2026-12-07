"""Offline/local console; credentials are environment-only."""
import argparse
from pathlib import Path
import sys
from .factory import create_operator, operator_state_filename


def main():
    # Redirected Windows output may otherwise inherit cp1251, which cannot
    # encode menu symbols such as ₽. Files and pipes use one explicit encoding.
    for stream in (sys.stdout, sys.stderr):
        if callable(getattr(stream, "reconfigure", None)):
            stream.reconfigure(encoding="utf-8")
    if not sys.stdin.isatty() and callable(getattr(sys.stdin, "reconfigure", None)):
        sys.stdin.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", default="data/paradnaya.json")
    parser.add_argument("--state")
    parser.add_argument("--session", default="local-paradnaya")
    parser.add_argument("--message")
    args = parser.parse_args()
    state_path = args.state or Path("runtime") / operator_state_filename(args.catalog)
    operator = create_operator(args.catalog, state_path)
    try:
        if args.message:
            print(operator.handle(args.session, args.message)["text"])
        else:
            print("KOFE — локальный диалог. /help показывает команды, Ctrl+C завершает.")
            while True:
                print(operator.handle(args.session, input("> "))["text"])
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        operator.close()


if __name__ == "__main__":
    main()
