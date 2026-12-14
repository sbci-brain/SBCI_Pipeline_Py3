# The image every job runs in, pinned by digest so that every clone of this release uses the
# same one. Read by get_image.sbatch (which fetches it) and runtime_env.sh (the Docker route).
REPOSITORY=sdszhauk/sbci-image
TAG=20261205
DIGEST=sha256:c352b52bea2a622a67aa78ec3131ce6ac75820094467df4673f3896f6c3ab7ea
