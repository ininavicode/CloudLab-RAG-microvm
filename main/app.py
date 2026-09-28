import traceback
import os
import json
import time
import subprocess
import threading

# Capture the exact moment the Python runtime starts executing our code
_APP_INIT_START = time.perf_counter()

import tempfile
import boto3
import lancedb
import pyarrow as pa
from contextlib import asynccontextmanager
from fastapi import FastAPI, UploadFile, File, HTTPException
from pydantic import BaseModel

from langchain_aws import BedrockEmbeddings
from langchain_text_splitters import CharacterTextSplitter
from langchain_community.document_loaders import PyPDFLoader

# Configuration
LANCEDB_PATH = "/tmp/lancedb_data"
TABLE_NAME = "rag_chunks"
BEDROCK_MODEL_ID = "amazon.titan-embed-text-v1"

S3_BUCKET = None
try:
    with open("config.json") as f:
        config = json.load(f)
        S3_BUCKET = config.get("S3_BUCKET")
except Exception:
    pass

# Globals initialized at startup, not at import time
embeddings = None
db = None
s3_client = None
bedrock_connection_creation_ms = 0.0
s3_client_connection_creation_ms = 0.0
db_connect_ms = 0.0
embeddings_read_ms = 0.0

# ── Helpers (Iguales que en la Lambda) ─────────────────────────────────────────

def _ms() -> int:
    """Current epoch time in milliseconds (equivalent to Date.now())."""
    return int(time.time() * 1000)

def _perf() -> float:
    """High-resolution monotonic time in milliseconds (equivalent to performance.now())."""
    return time.perf_counter() * 1000

# ── Ciclo de Vida y Hooks ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize resources after the process is fully running inside the MicroVM."""
    global embeddings, db, s3_client, s3_client_connection_creation_ms, db_connect_ms, embeddings_read_ms
    os.makedirs(LANCEDB_PATH, exist_ok=True)
    
    s3_client_start = time.perf_counter() * 1000
    s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    s3_client_connection_creation_ms = round((time.perf_counter() * 1000) - s3_client_start, 3)
    
    if S3_BUCKET:
        # For this test, we do NOT download the tarball from S3, 
        # as the data is already in the snapshot and we want to test cold disk reads.
        pass

    embeddings = BedrockEmbeddings(
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        model_id=BEDROCK_MODEL_ID
    )
    
    t_db = _perf()
    db = lancedb.connect(LANCEDB_PATH)
    db_connect_ms = round(_perf() - t_db, 3)
    global _APP_INIT_END
    _APP_INIT_END = time.perf_counter()
    yield

app = FastAPI(lifespan=lifespan)

class QueryRequest(BaseModel):
    question: str

class IngestRequest(BaseModel):
    s3_key: str

ready_ingestion_started = False
ready_ingestion_completed = False

def do_ready_ingestion():
    global ready_ingestion_completed, embeddings, db, s3_client
    try:
        print("[ready_hook] Starting background ingestion of all PDFs in S3...")
        if not S3_BUCKET:
            print("[ready_hook] S3_BUCKET not set. Skipping ingestion.")
            ready_ingestion_completed = True
            return

        if not s3_client:
            s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
        
        if not embeddings:
            embeddings = BedrockEmbeddings(
                region_name=os.environ.get("AWS_REGION", "us-east-1"),
                model_id=BEDROCK_MODEL_ID
            )
            
        if not db:
            db = lancedb.connect(LANCEDB_PATH)

        create_table = False
        try:
            table = db.open_table(TABLE_NAME)
        except Exception:
            create_table = True

        if create_table:
            schema = pa.schema([
                pa.field("vector", pa.list_(pa.float32(), 1536)),
                pa.field("text", pa.string()),
            ])
            table = db.create_table(TABLE_NAME, schema=schema)

        response = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix="pdfs/")
        if 'Contents' not in response:
            print("[ready_hook] No PDFs found in S3 under pdfs/ prefix.")
        else:
            ingested_count = 0
            for obj in response['Contents']:
                key = obj['Key']
                if not key.endswith(".pdf"):
                    continue
                if ingested_count >= 2:
                    print("[ready_hook] Reached limit of 2 documents for testing. Stopping ingestion.")
                    break

                print(f"[ready_hook] Ingesting {key}...")
                
                with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
                    tmp_path = tmp.name
                    
                s3_client.download_file(S3_BUCKET, key, tmp_path)
                
                splitter = CharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
                loader = PyPDFLoader(tmp_path)
                docs = loader.load_and_split(splitter)
                texts = [doc.page_content for doc in docs]
                
                os.remove(tmp_path)
                
                if texts:
                    vectors = embeddings.embed_documents(texts)
                    rows = [
                        {"vector": vectors[i], "text": texts[i]}
                        for i in range(len(texts))
                    ]
                    table.add(rows)
                print(f"[ready_hook] Finished {key}.")
                ingested_count += 1
                
        print("[ready_hook] Ingestion complete. Dropping OS page cache...")
        subprocess.run(["sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"], check=True)
        print("[ready_hook] Caches dropped.")
        
    except Exception as e:
        print(f"[ready_hook] Error during ingestion: {e}")
        traceback.print_exc()
    finally:
        ready_ingestion_completed = True

@app.post("/aws/lambda-microvms/runtime/v1/ready")
async def ready_hook():
    """Hook called during image build to trigger the Firecracker snapshot.
    Returns 503 while ingestion is in progress, 200 when done.
    """
    global ready_ingestion_started, ready_ingestion_completed
    
    if ready_ingestion_completed:
        return {"status": "ready"}
        
    if not ready_ingestion_started:
        ready_ingestion_started = True
        t = threading.Thread(target=do_ready_ingestion, daemon=True)
        t.start()
        
    raise HTTPException(status_code=503, detail="Ingesting documents, not ready yet")

@app.post("/aws/lambda-microvms/runtime/v1/run")
async def run_hook():
    """Hook called after snapshot restore, before routing external traffic.
    Re-initializes connections to prevent stale OS sockets post-suspend.
    """
    global embeddings, db, bedrock_connection_creation_ms, s3_client, s3_client_connection_creation_ms, db_connect_ms, embeddings_read_ms
    
    s3_client_start = time.perf_counter() * 1000
    s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    s3_client_connection_creation_ms = round((time.perf_counter() * 1000) - s3_client_start, 3)
    
    if S3_BUCKET:
        pass
            
    t_start = _perf()
    embeddings = BedrockEmbeddings(
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        model_id=BEDROCK_MODEL_ID
    )
    bedrock_connection_creation_ms = round(_perf() - t_start, 3)

    t_db = _perf()
    db = lancedb.connect(LANCEDB_PATH)
    db_connect_ms = round(_perf() - t_db, 3)
    return {"status": "running"}

@app.post("/aws/lambda-microvms/runtime/v1/resume")
async def resume_hook():
    """Hook called after MicroVM resumes from suspended state.
    Re-establishes network connections, refresh credentials, validate state. 
    The MicroVM remains in SUSPENDED state while this hook executes.
    """
    global embeddings, db, bedrock_connection_creation_ms, s3_client, s3_client_connection_creation_ms, db_connect_ms
    
    s3_client_start = time.perf_counter() * 1000
    session = boto3.Session()
    s3_client = session.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    s3_client_connection_creation_ms = round((time.perf_counter() * 1000) - s3_client_start, 3)

    t_start = _perf()
    embeddings = BedrockEmbeddings(
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        model_id=BEDROCK_MODEL_ID
    )
    bedrock_connection_creation_ms = round(_perf() - t_start, 3)

    t_db = _perf()
    db = lancedb.connect(LANCEDB_PATH)
    db_connect_ms = round(_perf() - t_db, 3)
    return {"status": "running"}


def _sync_lancedb_to_s3():
    pass

@app.post("/aws/lambda-microvms/runtime/v1/suspend")
async def suspend_hook():
    """Hook called before MicroVM suspends."""
    return {"status": "suspended"}

@app.post("/aws/lambda-microvms/runtime/v1/terminate")
async def terminate_hook():
    """Hook called before MicroVM terminates."""
    return {"status": "terminated"}

# ── Endpoints ──────────────────────────────────────────────────────────────────



@app.get("/init-time")
async def get_init_time():
    """Returns the one-time cold start initialization time of the application."""
    if '_APP_INIT_END' not in globals():
        return {"init_time_ms": 0}
    return {"init_time_ms": round((_APP_INIT_END - _APP_INIT_START) * 1000)}

@app.post("/ingest")
async def ingest_document(request: IngestRequest):
    global bedrock_connection_creation_ms, s3_client_connection_creation_ms, db_connect_ms, embeddings_read_ms
    server_entry_epoch_ms = _ms()
    handler_start = _perf()

    if not request.s3_key.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")

    try:
        # 1. Download file from S3
        t_file_read = _perf()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp_path = tmp.name
            
        s3_client.download_file(S3_BUCKET, request.s3_key, tmp_path)
        file_read_ms = round(_perf() - t_file_read)

        print("DOWNLOADED FILE")

        # 2. Carga y Chunking (Langchain - Igual que Lambda)
        t_load_split = _perf()
        splitter = CharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
        loader = PyPDFLoader(tmp_path)
        docs = loader.load_and_split(splitter)
        texts = [doc.page_content for doc in docs]
        pdf_read_ms = round(_perf() - t_load_split)   # harness key: pdf_read_ms

        # Limpieza del archivo temporal
        os.remove(tmp_path)

        if not texts:
            server_total_ms = round(_perf() - handler_start)
            return {
                "message": "No text extracted from PDF",
                "server_entry_epoch_ms": server_entry_epoch_ms,
                "timings": {
                    "server_total_ms": server_total_ms,
                    "file_read_ms": file_read_ms,
                    "pdf_read_ms": pdf_read_ms,
                    "bedrock_ms": 0,
                    "db_rows_creation_ms": 0,
                    "lance_table_open_ms": 0,
                    "lance_insert_rows_ms": 0,
                    "s3_client_connection_creation_ms": s3_client_connection_creation_ms,
                    "bedrock_connection_creation_ms": bedrock_connection_creation_ms,
                    "db_connect_ms": db_connect_ms,
                    "embeddings_read_ms": embeddings_read_ms,
                }
            }

        # 3. Bedrock Embeddings (Langchain Secuencial - Igual que Lambda)
        t_embed = _perf()
        vectors = embeddings.embed_documents(texts)
        bedrock_ms = round(_perf() - t_embed)

        # 4. Preparar filas de LanceDB
        t_rows = _perf()
        rows = [
            {"vector": vectors[i], "text": texts[i]}
            for i in range(len(texts))
        ]
        db_rows_ms = round(_perf() - t_rows)

        # 5. Guardado en LanceDB — timer split into open/create + insert
        t_lance_open = _perf()
        create_table = False
        try:
            table = db.open_table(TABLE_NAME)
        except Exception:
            create_table = True
        lance_table_open_ms = round(_perf() - t_lance_open)

        if create_table:
            schema = pa.schema([
                pa.field("vector", pa.list_(pa.float32(), 1536)),
                pa.field("text", pa.string()),
            ])
            table = db.create_table(TABLE_NAME, schema=schema)

        t_lance_insert = _perf()
        table.add(rows)
        lance_insert_rows_ms = round(_perf() - t_lance_insert)

        server_total_ms = round(_perf() - handler_start)

        temp_bedrock_connection_creation_ms = bedrock_connection_creation_ms
        temp_s3_client_connection_creation_ms = s3_client_connection_creation_ms
        temp_db_connect_ms = db_connect_ms
        temp_embeddings_read_ms = embeddings_read_ms
        bedrock_connection_creation_ms = 0
        s3_client_connection_creation_ms = 0
        db_connect_ms = 0
        embeddings_read_ms = 0
        
        return {
            "message": f"Successfully ingested {len(texts)} chunks from {request.s3_key}",
            "server_entry_epoch_ms": server_entry_epoch_ms,
            "timings": {
                "server_total_ms": server_total_ms,
                "file_read_ms": file_read_ms,
                "pdf_read_ms": pdf_read_ms,
                "bedrock_ms": bedrock_ms,
                "db_rows_creation_ms": db_rows_ms,
                "lance_table_open_ms": lance_table_open_ms,
                "lance_insert_rows_ms": lance_insert_rows_ms,
                "s3_client_connection_creation_ms": temp_s3_client_connection_creation_ms,
                "bedrock_connection_creation_ms": temp_bedrock_connection_creation_ms,
                "db_connect_ms": temp_db_connect_ms,
                "embeddings_read_ms": temp_embeddings_read_ms,
            }
        }
    except Exception as e:
        tb_str = traceback.format_exc()
        print(f"[ingest] Error:\n{tb_str}")
        raise HTTPException(status_code=500, detail=f"{e}\n\nTraceback:\n{tb_str}")


@app.post("/query")
async def query_documents(request: QueryRequest):
    global bedrock_connection_creation_ms, s3_client_connection_creation_ms, db_connect_ms, embeddings_read_ms
    server_entry_epoch_ms = _ms()
    handler_start = _perf()

    if TABLE_NAME not in db.table_names():
        raise HTTPException(status_code=404, detail="No documents ingested yet")

    try:
        # Abrir tabla LanceDB
        t_lance_open = _perf()
        table = db.open_table(TABLE_NAME)
        lancedb_open_ms = round(_perf() - t_lance_open)

        # 1. Inferencia de Bedrock para la pregunta (Igual que Lambda)
        t_bedrock = _perf()
        query_vector = embeddings.embed_query(request.question)
        bedrock_ms = round(_perf() - t_bedrock)

        # 2. Búsqueda Vectorial (Límite 4 y selector - Igual que Lambda)
        t_lancedb_search = _perf()
        results = (
            table.search(query_vector)
                 .limit(4)
                 .select(["text"])
                 .to_list()
        )
        lancedb_search_ms = round(_perf() - t_lancedb_search)  # harness key: lancedb_search_ms

        # 3. Formateo de Contexto
        t_context = _perf()
        docs = [r["text"] for r in results]
        context = "\n\n".join(docs)
        vector_strip_ms = round(_perf() - t_context)           # harness key: vector_strip_ms

        server_total_ms = round(_perf() - handler_start)

        global bedrock_connection_creation_ms, s3_client_connection_creation_ms, db_connect_ms, embeddings_read_ms
        temp_bedrock_connection_creation_ms = bedrock_connection_creation_ms
        temp_s3_client_connection_creation_ms = s3_client_connection_creation_ms
        temp_db_connect_ms = db_connect_ms
        temp_embeddings_read_ms = embeddings_read_ms
        bedrock_connection_creation_ms = 0
        s3_client_connection_creation_ms = 0
        db_connect_ms = 0
        embeddings_read_ms = 0

        return {
            "results": results,
            "server_entry_epoch_ms": server_entry_epoch_ms,
            "context_length_chars": len(context),
            "timings": {
                "server_total_ms": server_total_ms,
                "lancedb_open_ms": lancedb_open_ms,
                "bedrock_ms": bedrock_ms,
                "lancedb_search_ms": lancedb_search_ms,
                "vector_strip_ms": vector_strip_ms,
                "s3_client_connection_creation_ms": temp_s3_client_connection_creation_ms,
                "bedrock_connection_creation_ms": temp_bedrock_connection_creation_ms,
                "db_connect_ms": temp_db_connect_ms,
                "embeddings_read_ms": temp_embeddings_read_ms,
            }
        }
    except Exception as e:
        tb_str = traceback.format_exc()
        print(f"[query] Error:\n{tb_str}")
        raise HTTPException(status_code=500, detail=f"{e}\n\nTraceback:\n{tb_str}")