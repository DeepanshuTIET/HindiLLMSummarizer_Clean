"""
FastAPI Backend for MultiLanguage AI Text Summarizer
Modern, async API with support for Text, URL, PDF, and YouTube summarization
"""

import os
import re
import sys
import traceback
from pathlib import Path
from typing import Literal

# UTF-8 console output (Windows defaults to cp1252 and crashes on Hindi text)
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI, Request, Form, File, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from src.core.summarizer import SummarizerService, _temp_path
from src.utils.pdf_utils import PDFProcessor
from src.utils.youtube_utils import YouTubeProcessor

app = FastAPI(
    title="MultiLanguage AI Text Summarizer",
    description="Professional AI-powered text summarization in Hindi and English",
    version="2.0.0"
)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

summarizer_service = SummarizerService()
pdf_processor = PDFProcessor()
youtube_processor = YouTubeProcessor(summarizer_service)

Language = Literal["hindi", "english"]
Length = Literal["short", "medium", "long", "auto"]
MAX_TEXT_CHARS = 50_000
MAX_PDF_BYTES = 10 * 1024 * 1024


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    """User-input problems (empty text, bad URL, no captions...) -> 400 with the message."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    traceback.print_exception(exc)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong while processing your request."})


@app.on_event("startup")
async def startup_event():
    """Pre-load model on startup to reduce cold start time"""
    print("[INFO] Starting up Hindi LLM Summarizer...")
    print("[INFO] Pre-loading AI model (this may take a moment)...")
    try:
        await summarizer_service.load_model()
        print("[OK] Startup complete! Model ready.")
    except Exception as e:
        print(f"[WARN] Model loading failed: {e}")
        print("[INFO] App will use extractive summarization only")


class SummarizeRequest(BaseModel):
    text: str = Field(..., max_length=MAX_TEXT_CHARS)
    language: Language = "hindi"
    summary_length: Length = "auto"


class SummarizeURLRequest(BaseModel):
    url: str = Field(..., max_length=2048)
    language: Language = "hindi"
    summary_length: Length = "auto"


def _clamp_language(language: str) -> str:
    return language if language in ("hindi", "english") else "hindi"


# Web Routes
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """Language selection page"""
    return templates.TemplateResponse("index.html", {"request": request, "title": "MultiLanguage AI Text Summarizer"})


@app.get("/summarizer", response_class=HTMLResponse)
async def summarizer_dashboard(request: Request, language: str = "hindi"):
    """Main summarizer dashboard"""
    return templates.TemplateResponse("summarizer.html", {
        "request": request, "language": _clamp_language(language), "title": "Summarizer Dashboard"
    })


@app.get("/result", response_class=HTMLResponse)
async def result_page(request: Request, title: str = "Summary", language: str = "hindi"):
    """Results page - the summary itself is read from sessionStorage by the page"""
    return templates.TemplateResponse("result.html", {
        "request": request, "title": title, "language": _clamp_language(language)
    })


@app.get("/health")
async def health_check():
    """Health check endpoint with model status"""
    return {
        "status": "healthy",
        "message": "MultiLanguage AI Text Summarizer is running!",
        "model_status": "loaded" if summarizer_service.model_loaded else "loading",
        "cold_start": not summarizer_service.model_loaded
    }


# API Endpoints
@app.post("/api/summarize/text")
async def summarize_text(request: SummarizeRequest):
    result = await summarizer_service.summarize_text(request.text, request.language, request.summary_length)
    return {"success": True, **result}


@app.post("/api/summarize/url")
async def summarize_url(request: SummarizeURLRequest):
    result = await summarizer_service.summarize_url(request.url, request.language, request.summary_length)
    return {"success": True, **result}


@app.post("/api/summarize/pdf")
async def summarize_pdf(
    file: UploadFile = File(...),
    language: Language = Form("hindi"),
    summary_length: Length = Form("auto")
):
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")
    data = await file.read(MAX_PDF_BYTES + 1)
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF is too large (maximum 10 MB)")

    path = _temp_path(".pdf")
    try:
        with open(path, "wb") as f:
            f.write(data)
        text = await pdf_processor.extract_text(path)
    finally:
        os.unlink(path)
    if not text:
        raise HTTPException(status_code=400, detail="No readable text found in PDF (scanned/image-only PDFs are not supported)")

    result = await summarizer_service.summarize_text(text, language, summary_length)
    return {"success": True, **result, "filename": file.filename, "file_type": "PDF"}


@app.post("/api/summarize/youtube")
async def summarize_youtube(request: SummarizeURLRequest):
    result = await youtube_processor.summarize_video(request.url, request.language, request.summary_length)
    return {"success": True, **result}


EXPORTS = {
    "pdf": ("pdf", "application/pdf", summarizer_service.export_pdf),
    "word": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", summarizer_service.export_word),
    "markdown": ("md", "text/markdown", summarizer_service.export_markdown),
}


@app.post("/api/export/{kind}")
async def export_summary(
    kind: Literal["pdf", "word", "markdown"],
    summary: str = Form(...),
    title: str = Form("Summary"),
    language: Language = Form("hindi")
):
    """Export summary as PDF, Word or Markdown; temp file is deleted after sending."""
    if not summary.strip():
        raise HTTPException(status_code=400, detail="Summary cannot be empty")
    if len(summary) > MAX_TEXT_CHARS:
        raise HTTPException(status_code=400, detail="Summary too long to export. Please use Short or Medium summary length.")

    ext, media_type, export = EXPORTS[kind]
    path = await export(summary=summary, title=title, language=language)
    filename = re.sub(r'[\\/:*?"<>|\s]+', "_", title).strip("_") or "Summary"
    return FileResponse(path, media_type=media_type, filename=f"{filename}.{ext}",
                        background=BackgroundTask(os.unlink, path))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
