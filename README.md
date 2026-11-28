# Filtered XMLTV guide

Discover EPG links from the existing public index, filter to IPTV-org TVG IDs, and publish a compact guide twice daily through GitHub Actions and Pages. No ProxFin credentials are needed or stored. Publish only listings you have permission to redistribute.

1. Create a new public repository `my-iptv-epg-filtered` and upload/push these files (including `.github/workflows/update-epg.yml`).
2. In repository Settings > Pages, choose GitHub Actions as the source.
3. In Actions > Build and publish EPG, choose Run workflow on the default branch.
4. Check the run and `report.json`. A failed build will not deploy. Up to 10% failed source downloads are tolerated and listed in the report.
5. Back up ProxFin before adding the resulting guide URL as a new XMLTV source. The IDs are the original playlist IDs, not exported numeric IDs. Test mapping and output before removing any old sources.

The initial guide retains current and upcoming programmes for 48 hours (including programmes already in progress); keeps essential programme fields; limits uncompressed XML to 32 MiB; and matches exact IDs, or a suffix-free EPG ID to a unique playlist ID. It never matches differing explicit suffixes. Existing mappings may require reassignment in ProxFin. Filtering is against the public IPTV-org playlist, not a private active-channel export.

Configuration: `GUIDE_HOURS`, `MAX_XML_MIB`, `MAX_FAILURE_PERCENT`, `EPG_PAGE`, `M3U_URL` environment variables in the build step. GitHub can delay or disable scheduled workflows (including after inactivity). First build may be lengthy because every source is processed.
