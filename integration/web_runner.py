"""Run the existing CLI with a graceful Windows break handler."""
import signal
import sys
import os
import threading
import time
import _thread
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import main

if __name__ == '__main__':
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    stop_file = os.environ.get('ANIME_WEB_STOP_FILE')
    if stop_file:
        def watch_stop():
            while True:
                if Path(stop_file).exists():
                    _thread.interrupt_main()
                    return
                time.sleep(.25)
        threading.Thread(target=watch_stop,daemon=True).start()
    raise SystemExit(main())
