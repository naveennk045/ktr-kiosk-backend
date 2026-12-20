"""Temporary in-house menu management, replacing the Petpooja menu for ~2 months.

Each item is one Petpooja-shaped JSON document in ``temp_data`` (category, taxes and add-on
groups embedded); ``temp_items`` lists it per store with availability. The kiosk menu is rebuilt
per store in the exact Petpooja shape, so ``PetpoojaMapper`` and everything after it is unchanged.
See docs/temp-menu-management.md.
"""
