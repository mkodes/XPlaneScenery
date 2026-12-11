import sys

from .checks import missing_requirements

problems = missing_requirements()
if problems:
    msg = ("Some required Python packages are missing or too old:\n\n  - " + "\n  - ".join(problems) +
           "\n\nInstall them with:\n\n  python -m pip install -r requirements.txt")
    print(msg, file=sys.stderr)
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror("X-Plane Scenery Builder", msg)
    except Exception:
        pass
    sys.exit(1)

if len(sys.argv) > 1 and sys.argv[1] in ("build", "-h", "--help"):
    from .cli import main
    sys.exit(main(sys.argv[1:]))
else:
    from .app import main
    main()
