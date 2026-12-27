"""Time recording and undo on this computer: python examples/measure.py

For each workspace size it prints the median of several tries, in seconds:
a command alone, the same command recorded, and an undo that puts back a file.
"""
import statistics
import tempfile
import time

from agentbox import Manager, Recorder, Store

TRIES = 5
SIZES = ((10, 1), (200, 10), (2000, 10))  # files, KB each


def median(action):
    times = []
    for i in range(TRIES):
        began = time.perf_counter()
        action(i)
        times.append(time.perf_counter() - began)
    return statistics.median(times)


def main():
    print(f"{'files':>6} {'MB':>5} {'command':>8} {'recorded':>9} {'undo':>6}")
    # Its own history, which goes away afterwards.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data:
        manager = Manager()
        recorder = Recorder(manager, Store(data))
        for files, kb in SIZES:
            run = recorder.start("measure", ttl=900)["id"]
            box = manager.create(ttl=900)
            try:
                recorder.exec(run, ["python", "-c", "import os\n"
                                    f"for i in range({files}):\n"
                                    f"    open(f'{{i}}.txt', 'wb').write(os.urandom({kb * 1024}))"])
                alone = median(lambda i: manager.exec(box.id, "true"))
                recorded = median(lambda i: recorder.exec(run, f"echo {i} > 0.txt"))
                undo = median(lambda i: recorder.undo(run, 1 + i % 2))
                print(f"{files:>6} {files * kb / 1024:>5.1f} {alone:>8.2f} {recorded:>9.2f} {undo:>6.2f}")
            finally:
                manager.delete(box.id)
                recorder.forget(run)


if __name__ == "__main__":
    main()
