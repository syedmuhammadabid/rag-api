from pathlib import Path
from uuid import uuid4
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import Field
from pydantic import BaseModel  # Pydantic validates incoming request data
import ollama
import chromadb
from chromadb.utils.embedding_functions.ollama_embedding_function import (
    OllamaEmbeddingFunction,
)

app = FastAPI()

@app.get("/", include_in_schema=False)
def home():
    return FileResponse(Path(__file__).with_name("index.html"))

# Connect to the same ChromaDB collection you built in Step 2
client = chromadb.PersistentClient(path="./chroma_db")

ef = OllamaEmbeddingFunction(
    model_name="nomic-embed-text",
    url="http://localhost:11434",
)

collection = client.get_or_create_collection(
    name="personal_profile",
    embedding_function=ef,
)



# Define the expected shape of incoming data for the POST endpoint
class DocumentSubmission(BaseModel):
    user_name: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=50000)


@app.post("/documents")  # POST endpoint - accepts data in the request body
def add_document(submission: DocumentSubmission):
    # Split the submitted profile into chunks by paragraph
    chunks = [chunk.strip() for chunk in submission.content.replace("\r\n", "\n").split("\n\n") if chunk.strip()]
    if not chunks or not submission.user_name.strip():
        raise HTTPException(422, "Enter a document name and some text.")
    if len(chunks) > 200 or any(len(c) > 3000 for c in chunks):
        raise HTTPException(422, "Use up to 200 paragraphs of 3,000 characters each.")
    document_id = uuid4().hex

    # Store each chunk in ChromaDB with the user's name attached as metadata
    collection.add(
        ids=[f"{document_id}-chunk{i}" for i in range(len(chunks))],
        documents=chunks,
        metadatas=[
            {"source": "profile", "user_name": submission.user_name, "chunk_index": i, "document_id": document_id}
            for i in range(len(chunks))  # user_name metadata lets us filter by user later
        ],
    )

    return {
        "message": f"Added {len(chunks)} chunks for user '{submission.user_name}'.",
        "user_name": submission.user_name,
        "chunks_added": len(chunks),
        "document_id": document_id,
    }
    

@app.get("/ask")
def ask(question: str, user: str = None):  # user is optional, None means search all profiles
    return retrieve(question, user)


class Question(BaseModel):
    document_id: str = Field(pattern="^[0-9a-f]{32}$")
    question: str = Field(min_length=1, max_length=500)


@app.post("/query")
def query(request: Question):
    if not request.question.strip():
        raise HTTPException(422, "Enter a question.")
    return retrieve(request.question, document_id=request.document_id)


def retrieve(question, user=None, document_id=None):
    # Build the query parameters
    query_params = {
        "query_texts": [question],
        "n_results": 2,
    }

    # If a user name was provided, only search that user's chunks
    if user:
        query_params["where"] = {"user_name": user}  # ChromaDB metadata filter
    if document_id:
        query_params["where"] = {"document_id": document_id}

    # Step 1: RETRIEVE - search ChromaDB for the most relevant chunks
    results = collection.query(**query_params)  # ** unpacks the dictionary as keyword arguments
    if not results["documents"][0]:
        raise HTTPException(404, "No passages found. Index a document first.")
    context = "\n\n".join(results["documents"][0])

    # Step 2: AUGMENT - build a prompt that includes the retrieved context
    augmented_prompt = f"""Use the following context to answer the question.
If the context doesn't contain relevant information, say so.

Context:
{context}

Question: {question}"""

    # Step 3: GENERATE - send the augmented prompt to the local LLM
    response = ollama.chat(
        model="qwen2.5:0.5b",
        messages=[{"role": "user", "content": augmented_prompt}],
    )

    # Return the answer along with metadata about the query
    return {
        "question": question,
        "answer": response["message"]["content"],
        "context_used": results["documents"][0],
        "sources": [
            {"paragraph": m["chunk_index"] + 1 if "chunk_index" in m else None,
             "name": m.get("user_name") or m.get("source"), "text": t}
            for m, t in zip(results["metadatas"][0], results["documents"][0])
        ],
        "filtered_by_user": user,  # Shows which user was filtered (or None for all)
    }
