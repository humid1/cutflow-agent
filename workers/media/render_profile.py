"""Rendered output profile version shared by the API and media workers."""

# Bump whenever rendered pixels or subtitle layout change so previews confirmed
# under an older renderer cannot be reused for a newer export.
RENDER_VERSION = 'portrait-v3'
