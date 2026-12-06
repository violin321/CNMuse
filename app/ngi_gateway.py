"""Compatibility shim; implementation lives in sidecars/ngi_gateway.py."""
from sidecars.ngi_gateway import *  # noqa: F401, F403
from sidecars.ngi_gateway import main

if __name__ == "__main__":
    main()
