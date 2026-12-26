import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from org.metadatacenter.taskexecutor.ShellTaskExecutor import _free_port
from org.metadatacenter.util.local_stack_lock import local_stack, LocalStackBusy

ROOT = Path(__file__).resolve().parents[1]

HOLDER = """
import sys, time
from org.metadatacenter.util.local_stack_lock import local_stack, LocalStackBusy
with local_stack(sys.argv[1], report=lambda _line: None):
    print("held", flush=True)
    time.sleep(1.5)
"""


class LocalStackLockTest(unittest.TestCase):
    def test_a_process_takes_the_stack_again_without_waiting_for_itself(self):
        """The reactor's smoke is the smoke `test e2e` runs, so it takes the lock it already holds."""
        with tempfile.TemporaryDirectory() as home:
            reports = []
            with local_stack(home, reports.append):
                with local_stack(home, reports.append):
                    pass
            self.assertEqual([], reports)

    def test_a_second_process_waits_for_the_holder_and_names_it(self):
        with tempfile.TemporaryDirectory() as home:
            holder = subprocess.Popen([sys.executable, "-c", HOLDER, home], cwd=ROOT,
                                      stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual("held", holder.stdout.readline().strip())
                reports, asked = [], time.monotonic()
                with local_stack(home, reports.append):
                    # The holder keeps it for 1.5 s after saying so, and this waited that out.
                    self.assertGreater(time.monotonic() - asked, 1.0)
                self.assertEqual([f"Waiting for PID {holder.pid} to finish its local stack operation."],
                                 reports)
            finally:
                holder.kill()
                holder.wait()
                holder.stdout.close()


    def test_scheduled_measurements_skip_instead_of_waiting_for_a_busy_stack(self):
        with tempfile.TemporaryDirectory() as home:
            holder = subprocess.Popen([sys.executable, "-c", HOLDER, home], cwd=ROOT,
                                      stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual("held", holder.stdout.readline().strip())
                with self.assertRaises(LocalStackBusy):
                    with local_stack(home, wait=False):
                        self.fail("acquired a busy stack")
            finally:
                holder.kill(); holder.wait(); holder.stdout.close()


class SharedHoldTest(unittest.TestCase):
    """Threads of one process share a hold, and another process waits until the last one leaves."""

    @staticmethod
    def free(home):
        script = ("import sys\n"
                  "from org.metadatacenter.util.local_stack_lock import local_stack, LocalStackBusy\n"
                  "try:\n"
                  "    with local_stack(sys.argv[1], wait=False): print('free')\n"
                  "except LocalStackBusy: print('busy')\n")
        return subprocess.run([sys.executable, "-c", script, home], cwd=ROOT, check=True,
                              capture_output=True, text=True).stdout.strip() == "free"

    def test_the_lock_outlives_the_thread_that_took_it_while_another_holds_it(self):
        with tempfile.TemporaryDirectory() as home:
            first_leaves, second_leaves = threading.Event(), threading.Event()
            entered = threading.Semaphore(0)

            def hold(leave):
                with local_stack(home):
                    entered.release()
                    leave.wait(30)

            first = threading.Thread(target=hold, args=(first_leaves,))
            first.start()
            entered.acquire()
            second = threading.Thread(target=hold, args=(second_leaves,))
            second.start()
            entered.acquire()
            first_leaves.set()
            first.join()
            self.assertFalse(self.free(home), "the first holder's exit released the second one's lock")
            second_leaves.set()
            second.join()
            self.assertTrue(self.free(home))
            with local_stack(home):
                self.assertFalse(self.free(home), "a later hold no longer takes the lock")

    def test_each_estate_has_its_own_lock(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as other:
            with local_stack(one):
                self.assertTrue(self.free(other))
                with local_stack(other):
                    self.assertFalse(self.free(other))
                self.assertFalse(self.free(one))

    def test_many_threads_leave_the_lock_free(self):
        with tempfile.TemporaryDirectory() as home:
            def enter():
                for _ in range(50):
                    with local_stack(home):
                        pass

            threads = [threading.Thread(target=enter) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertTrue(self.free(home))

    def test_a_thread_joining_a_refused_hold_is_told_so_and_leaves_nothing_held(self):
        with tempfile.TemporaryDirectory() as home:
            holder = subprocess.Popen([sys.executable, "-c", HOLDER, home], cwd=ROOT,
                                      stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual("held", holder.stdout.readline().strip())
                for _ in range(2):
                    with self.assertRaises(LocalStackBusy), local_stack(home, wait=False):
                        self.fail("acquired a busy stack")
            finally:
                holder.kill()
                holder.wait()
                holder.stdout.close()
            with local_stack(home, wait=False):
                self.assertFalse(self.free(home))


class FreePortTest(unittest.TestCase):
    def test_a_copy_is_given_a_port_nothing_listens_on(self):
        port = _free_port()
        self.assertGreater(port, 0)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", port))


if __name__ == "__main__":
    unittest.main()
