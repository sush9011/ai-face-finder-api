import faiss
import numpy as np

EMBEDDING_DIMENSION = 512


def create_index():
    """
    Create a FAISS index for 512-dimensional
    FaceNet512 face embeddings.
    """

    return faiss.IndexFlatIP(
        EMBEDDING_DIMENSION
    )


def add_embedding(index, embedding):
    """
    Add one face embedding to the FAISS index.
    """

    vector = np.array(
        [embedding],
        dtype="float32"
    )

    # Normalize for cosine similarity
    faiss.normalize_L2(vector)

    index.add(vector)


def search_index(index, embedding, limit=None):
    """
    Search the FAISS index for matching faces.

    limit:
        Maximum number of vectors to return.
        If None, search the entire index.
    """

    vector = np.array(
        [embedding],
        dtype="float32"
    )

    # Normalize for cosine similarity
    faiss.normalize_L2(vector)

    if index.ntotal == 0:
        return np.array([]), np.array([])

    # Search all faces when limit is not provided
    search_count = (
        index.ntotal
        if limit is None
        else min(limit, index.ntotal)
    )

    distances, indices = index.search(
        vector,
        search_count
    )

    return distances[0], indices[0]