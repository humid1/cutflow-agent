"""Rendered output profile version shared by the API and media workers."""

# Bump whenever rendered pixels or subtitle layout change so previews confirmed
# under an older renderer cannot be reused for a newer export.
RENDER_VERSION = 'portrait-v3'

# Released profiles that were included in historical retry-request hashes.
# Preserve these entries when introducing a new renderer version.
LEGACY_RETRY_RENDER_VERSIONS = ('portrait-v2', 'portrait-v3')
