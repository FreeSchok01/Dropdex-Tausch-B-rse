# -*- coding: utf-8 -*-
"""
Legacy compatibility entry point.

The canonical Dropdex Streamlit application now lives in app.py.
This file remains so existing Streamlit deployments configured with the
former filename continue to start the same application.
"""

from app import main


if __name__ == "__main__":
    main()
