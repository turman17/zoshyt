"""Settings for all tests."""

import os

# No test may ask the network for a new version; those of `updates` ask a server of their own.
os.environ["ZOSHYT_NO_UPDATE_CHECK"] = "1"
