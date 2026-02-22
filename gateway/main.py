# gateway/main.py
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Any

import httpx
import jwt
from fastapi import Depends, FastAPI, HTTPException, Body, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
import bcrypt
from starlette.requests import Request

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="API Gateway", version="1.0.0")


# --- Structured error response ---
def error_response(status_code: int, detail: str | list, error_code: str | None = None) -> JSONResponse:
    """Return a consistent JSON error payload with status code."""
    body = {
        "detail": detail,
        "status_code": status_code,
    }
    if error_code:
        body["error_code"] = error_code
    return JSONResponse(status_code=status_code, content=body)


# Map status codes to generic error codes for consistent responses
DEFAULT_ERROR_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
    504: "GATEWAY_TIMEOUT",
}


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Format HTTPException with consistent error structure."""
    error_code = getattr(exc, "error_code", None) or DEFAULT_ERROR_CODES.get(exc.status_code, "ERROR")
    return error_response(
        status_code=exc.status_code,
        detail=exc.detail,
        error_code=error_code,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return 422 with field-level validation errors."""
    details = [
        {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
        for e in exc.errors()
    ]
    return error_response(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=details,
        error_code="VALIDATION_ERROR",
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all: log and return 500 with a safe message."""
    logger.exception("Unhandled error: %s", exc)
    return error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal error occurred. Please try again later.",
        error_code="INTERNAL_ERROR",
    )


@app.middleware("http")
async def log_requests_and_responses(request: Request, call_next):
    """Log every incoming request and the resulting response with timing."""
    client = request.client.host if request.client else "unknown"
    method = request.method
    path = request.url.path
    query = request.url.query
    start = time.perf_counter()

    logger.info("Request: %s %s%s -> client=%s", method, path, f"?{query}" if query else "", client)

    response = await call_next(request)
    duration_ms = (time.perf_counter() - start) * 1000
    logger.info("Response: %s %s -> %s (%.2f ms)", method, path, response.status_code, duration_ms)
    return response

# JWT config
SECRET_KEY = os.getenv("JWT_SECRET_KEY", "your-secret-key-change-in-production")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

# Demo user store (username -> bcrypt hash bytes). In production use a database.
FAKE_USERS_DB = {
    "admin": bcrypt.hashpw(b"admin", bcrypt.gensalt()),
}


def verify_password(plain_password: str, hashed_password: bytes) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password)


def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


async def get_current_user(token: str = Depends(oauth2_scheme)) -> dict:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str | None = payload.get("sub")
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token: missing subject",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return {"username": username}
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or malformed token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# Service URLs
SERVICES = {
    "student": "http://localhost:8001",
    "course": "http://localhost:8002",
}

async def forward_request(service: str, path: str, method: str, **kwargs) -> Any:
    """Forward request to the appropriate microservice. Propagates backend status and error body."""
    if service not in SERVICES:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown service: '{service}'. Available: {', '.join(SERVICES)}",
        )

    url = f"{SERVICES[service]}{path}"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            if method == "GET":
                response = await client.get(url, **kwargs)
            elif method == "POST":
                response = await client.post(url, **kwargs)
            elif method == "PUT":
                response = await client.put(url, **kwargs)
            elif method == "DELETE":
                response = await client.delete(url, **kwargs)
            else:
                raise HTTPException(
                    status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
                    detail=f"Method '{method}' is not allowed for this endpoint.",
                )

            # Propagate backend status and body (success or error)
            try:
                content = response.json() if response.text else None
            except Exception:
                content = {"detail": response.text or "Backend returned non-JSON response"}

            if response.is_success:
                return JSONResponse(content=content, status_code=response.status_code)
            # 4xx/5xx: return same status and backend detail when possible
            detail = content.get("detail", content) if isinstance(content, dict) else content
            return error_response(
                status_code=response.status_code,
                detail=detail,
                error_code="BACKEND_ERROR",
            )

    except httpx.ConnectError as e:
        logger.warning("Backend unreachable %s: %s", url, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Service '{service}' is unreachable. Please try again later.",
        )
    except httpx.TimeoutException as e:
        logger.warning("Backend timeout %s: %s", url, e)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"Service '{service}' did not respond in time.",
        )
    except httpx.RequestError as e:
        logger.warning("Backend request error %s: %s", url, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Error contacting service '{service}': {str(e)}",
        )

@app.get("/")
def read_root():
    return {"message": "API Gateway is running", "available_services": list(SERVICES.keys())}


@app.post("/token")
async def login_for_access_token(form_data: OAuth2PasswordRequestForm = Depends()):
    """Authenticate and return a JWT access token. Use username=admin, password=admin for demo."""
    hashed = FAKE_USERS_DB.get(form_data.username)
    if not hashed or not verify_password(form_data.password, hashed):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token = create_access_token(data={"sub": form_data.username})
    return {"access_token": access_token, "token_type": "bearer"}


# Student Service Routes (all require JWT)
@app.get("/gateway/students")
async def get_all_students(current_user: dict = Depends(get_current_user)):
    """Get all students through gateway"""
    return await forward_request("student", "/api/students", "GET")

@app.get("/gateway/students/{student_id}")
async def get_student(student_id: int, current_user: dict = Depends(get_current_user)):
    """Get a student by ID through gateway"""
    return await forward_request("student", f"/api/students/{student_id}", "GET")

@app.post("/gateway/students")
async def create_student(body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    """Create a new student through gateway"""
    return await forward_request("student", "/api/students", "POST", json=body)

@app.put("/gateway/students/{student_id}")
async def update_student(student_id: int, body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    """Update a student through gateway"""
    return await forward_request("student", f"/api/students/{student_id}", "PUT", json=body)

@app.delete("/gateway/students/{student_id}")
async def delete_student(student_id: int, current_user: dict = Depends(get_current_user)):
    """Delete a student through gateway"""
    return await forward_request("student", f"/api/students/{student_id}", "DELETE")

# Course Service Routes (all require JWT)
@app.get("/gateway/courses")
async def get_all_courses(current_user: dict = Depends(get_current_user)):
    """Get all courses through gateway"""
    return await forward_request("course", "/api/courses", "GET")

@app.get("/gateway/courses/{course_id}")
async def get_course(course_id: int, current_user: dict = Depends(get_current_user)):
    """Get a course by ID through gateway"""
    return await forward_request("course", f"/api/courses/{course_id}", "GET")

@app.post("/gateway/courses")
async def create_course(body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    """Create a new course through gateway"""
    return await forward_request("course", "/api/courses", "POST", json=body)

@app.put("/gateway/courses/{course_id}")
async def update_course(course_id: int, body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    """Update a course through gateway"""
    return await forward_request("course", f"/api/courses/{course_id}", "PUT", json=body)

@app.delete("/gateway/courses/{course_id}")
async def delete_course(course_id: int, current_user: dict = Depends(get_current_user)):
    """Delete a course through gateway"""
    return await forward_request("course", f"/api/courses/{course_id}", "DELETE")

