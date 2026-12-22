"""Conftest to work around pytest_python_requests plugin issue"""
import sys

# Remove the problematic entry point before pytest loads plugins
# This is executed during pytest collection/startup

# Patch early to prevent the trafaret issue
if 'pytest_python_requests' in sys.modules:
    del sys.modules['pytest_python_requests']

# Override the plugin mapping to exclude pytest_python_requests
def pytest_plugin_mapping():
    """Override plugin mapping to skip pytest_python_requests"""
    return {}
