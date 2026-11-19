import unittest
import sys
import os

# Run all tests in this directory.
#
# NOTE: we use os._exit() at the end instead of sys.exit(). A normal
# interpreter shutdown BLOCKS until every non-daemon thread has finished.
# Some of our production code (StreamServer) spawns threads; if a test
# leaves one behind, a plain sys.exit() would hang the whole process
# indefinitely (this is exactly the CI "lost communication" hang we saw).
# The test outcome is already decided by the time we get here, so force-
# exiting is both safe and correct for a test runner.
if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.dirname(__file__), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    code = 0 if result.wasSuccessful() else 1
    # Flush so the CI log captures everything before the hard exit.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
