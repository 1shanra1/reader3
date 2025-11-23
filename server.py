import os
import json
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from database import get_db_connection

# Load environment variables from .env file
load_dotenv()

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# Where are the book folders located? (Still needed for images)
BOOKS_DIR = "."

@app.get("/", response_class=HTMLResponse)
async def library_view(request: Request):
    """Lists all available processed books from the DB."""
    conn = get_db_connection()
    books = conn.execute('SELECT * FROM books').fetchall()
    conn.close()

    # Convert Row objects to dicts for the template
    books_data = []
    for book in books:
        books_data.append({
            "id": book["id"],
            "title": book["title"],
            "author": book["author"],
            # We can query chapter count if we want, or just leave it out for now
            "chapters": "?" 
        })

    return templates.TemplateResponse("library.html", {"request": request, "books": books_data})

@app.get("/read/{book_id}", response_class=HTMLResponse)
async def redirect_to_first_chapter(book_id: str):
    """Helper to just go to chapter 0."""
    return await read_chapter(book_id=book_id, chapter_index=0)

@app.get("/read/{book_id}/{chapter_index}", response_class=HTMLResponse)
async def read_chapter(request: Request, book_id: str, chapter_index: int):
    """The main reader interface."""
    conn = get_db_connection()
    
    # 1. Get Book Metadata
    book = conn.execute('SELECT * FROM books WHERE id = ?', (book_id,)).fetchone()
    if not book:
        conn.close()
        raise HTTPException(status_code=404, detail="Book not found")

    # 2. Get Chapter
    # We order by order_index to ensure we get the right one
    chapters = conn.execute('SELECT * FROM chapters WHERE book_id = ? ORDER BY order_index', (book_id,)).fetchall()
    
    if chapter_index < 0 or chapter_index >= len(chapters):
        conn.close()
        raise HTTPException(status_code=404, detail="Chapter not found")

    current_chapter = chapters[chapter_index]

    # 3. Parse TOC (stored as JSON)
    toc = json.loads(book["toc_json"])

    conn.close()

    # Calculate Prev/Next links
    prev_idx = chapter_index - 1 if chapter_index > 0 else None
    next_idx = chapter_index + 1 if chapter_index < len(chapters) - 1 else None

    return templates.TemplateResponse("reader.html", {
        "request": request,
        "book": book, # Row object, behaves like dict
        "toc": toc,   # Passed separately as list of dicts
        "chapters": chapters, # List of Row objects
        "current_chapter": current_chapter,
        "chapter_index": chapter_index,
        "book_id": book_id,
        "prev_idx": prev_idx,
        "next_idx": next_idx
    })

@app.get("/read/{book_id}/images/{image_name}")
async def serve_image(book_id: str, image_name: str):
    """
    Serves images specifically for a book.
    The HTML contains <img src="images/pic.jpg">.
    The browser resolves this to /read/{book_id}/images/pic.jpg.
    """
    # Security check: ensure book_id is clean
    safe_book_id = os.path.basename(book_id)
    safe_image_name = os.path.basename(image_name)

    img_path = os.path.join(BOOKS_DIR, safe_book_id, "images", safe_image_name)

    if not os.path.exists(img_path):
        raise HTTPException(status_code=404, detail="Image not found")

    return FileResponse(img_path)

# --- API: Notes ---

from pydantic import BaseModel

class NoteCreate(BaseModel):
    book_id: str
    chapter_id: str
    content: str
    selected_text: Optional[str] = ""

@app.post("/api/notes")
async def create_note(note: NoteCreate):
    conn = get_db_connection()
    c = conn.cursor()
    c.execute('''
        INSERT INTO notes (book_id, chapter_id, content, selected_text, created_at)
        VALUES (?, ?, ?, ?, datetime('now'))
    ''', (note.book_id, note.chapter_id, note.content, note.selected_text))
    conn.commit()
    note_id = c.lastrowid
    conn.close()
    return {"id": note_id, "status": "success"}

@app.get("/api/notes/{book_id}/{chapter_id}")
async def get_notes(book_id: str, chapter_id: str):
    conn = get_db_connection()
    notes = conn.execute('''
        SELECT * FROM notes 
        WHERE book_id = ? AND chapter_id = ? 
        ORDER BY created_at DESC
    ''', (book_id, chapter_id)).fetchall()
    conn.close()
    
    return [dict(n) for n in notes]

# --- API: Chat ---

import httpx

class ChatRequest(BaseModel):
    book_id: str
    chapter_id: str
    message: str
    model: str = "openai/gpt-5.1"

@app.post("/api/chat")
async def chat_with_book(req: ChatRequest):
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="OPENROUTER_API_KEY not set")

    conn = get_db_connection()
    # Fetch chapter content for context
    # We use the chapter_id (internal ID) to find the text
    chapter = conn.execute('''
        SELECT text_content, title FROM chapters 
        WHERE book_id = ? AND chapter_id = ?
    ''', (req.book_id, req.chapter_id)).fetchone()
    conn.close()

    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter context not found")

    context_text = chapter["text_content"][:20000] # Limit context to ~20k chars for safety
    
    system_prompt = f"""You are a helpful reading assistant. 
    The user is reading the book chapter titled "{chapter['title']}".
    
    Here is the content of the current chapter:
    ---
    {context_text}
    ---
    
    Answer the user's question based on this text. Be concise and helpful.
    """

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": req.message}
    ]

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "http://localhost:8123",
                    "X-Title": "Reader 3"
                },
                json={
                    "model": req.model,
                    "messages": messages
                },
                timeout=60.0
            )
            response.raise_for_status()
            data = response.json()
            reply = data['choices'][0]['message']['content']
            return {"reply": reply}

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                error_detail = "Rate limit exceeded. Please wait a moment or add credits to your OpenRouter account at https://openrouter.ai/credits"
            elif e.response.status_code == 402:
                error_detail = "Insufficient credits. Please add credits at https://openrouter.ai/credits"
            else:
                error_detail = f"OpenRouter error ({e.response.status_code}): {e.response.text}"
            print(f"OpenRouter Error: {error_detail}")
            raise HTTPException(status_code=502, detail=error_detail)
        except Exception as e:
            print(f"OpenRouter Error: {e}")
            raise HTTPException(status_code=502, detail=f"AI Provider Error: {str(e)}")

if __name__ == "__main__":
    import uvicorn
    print("Starting server at http://127.0.0.1:8123")
    uvicorn.run(app, host="127.0.0.1", port=8123)
