import sys

if "--local-data-core" in sys.argv:
    from localdata_core.__main__ import main
else:
    from easycore_local.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
