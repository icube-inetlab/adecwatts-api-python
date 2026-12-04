"""Read-only driver for the Adecwatts MV2 / 6I mains wattmeter USB stream.

Entry points: the ``adecwatts`` command (``cli``), ``pipeline.Pipeline`` (bytes
in, output lines out), ``config.load_config`` and ``transport.SerialPort``.
"""

__version__ = "0.1.0"
