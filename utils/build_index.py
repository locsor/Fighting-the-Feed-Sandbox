import ast
import pickle
from tqdm import tqdm

import datasets
import faiss
import numpy as np
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import HashingVectorizer
from sklearn.preprocessing import normalize


def safe_get(split, col, i, default=None):
    try:
        return split[col][i]
    except (KeyError, IndexError):
        return default

N_FEATURES = 2**15
N_COMPONENTS = 50
SPLIT = "train"

vectorizer = HashingVectorizer(n_features = 2**15)
transformer = TruncatedSVD(n_components=50, random_state=42)

dataset = datasets.load_dataset("The-data-company/TikTok-10M",
                       cache_dir="./")

X = dataset["train"]['challenges']

X = [ast.literal_eval(row) for row in X]
X = [' '.join(row) for row in X]

X = vectorizer.fit_transform(X)
print("Done with the vectorizer")
X = transformer.fit_transform(X)
print("Done with the transformer")
X = normalize(X, norm='l2')
print("Done with normalizaiton")

n = len(dataset['train'])

metadata = [np.arange(n), dataset["train"]['url'], dataset["train"]['challenges']]
print("Done with the metadata indexing")

d = X.shape[1]
index = faiss.IndexFlatIP(d)
index.add(X.astype('float32'))

with open("vectorizer.pkl", "wb") as f:
    pickle.dump(vectorizer, f)
with open("transformer.pkl", "wb") as f:
    pickle.dump(transformer, f)
with open("metadata.pkl", "wb") as f:
    pickle.dump(metadata, f)

faiss.write_index(index, "tiktok_index.faiss")

np.save("embeddings.npy", X)
