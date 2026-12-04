# -*- coding: utf-8 -*-
"""Kompatibler Einstiegspunkt für ältere Streamlit-Cloud-Konfigurationen.

Die eigentliche Anwendung befindet sich in app.py. Dieser Dateiname bleibt
als Alternative erhalten und startet exakt dieselbe Dropdex-Cloud-Oberfläche.
"""
from app import main

if __name__ == "__main__":
    main()
