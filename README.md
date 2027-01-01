# AI Face Finder API

Flask backend powering **AI Face Finder** (`insightface` + `onnxruntime` + `faiss-cpu`).

## Deployment (Google Cloud Run)
- Uses [Dockerfile](./Dockerfile) and slim [requirements.prod.txt](./requirements.prod.txt) (InsightFace + ONNX Runtime, without TensorFlow/DeepFace fallback).
- Recommended specs: **2 GiB – 4 GiB RAM**, **1–2 vCPU**, **Min instances: 0** (scales to zero when idle), **Max instances: 1** (keeps in-memory event state consistent), **Request timeout: 180s**.

## Required Environment Variables
- `FLASK_ENV`: `production`
- `FLASK_SECRET_KEY`: random secret string
- `ADMIN_EMAIL`: admin login email
- `ADMIN_PASSWORD_HASH`: Werkzeug password hash (`generate_password_hash(...)`)
- `CORS_ORIGINS`: `https://ai-face-finder-flame.vercel.app`
- `FRONTEND_URL`: `https://ai-face-finder-flame.vercel.app`
- `SUPABASE_URL` & `SUPABASE_SERVICE_ROLE_KEY`: *(optional, for persistent DB/settings)*
- `GOOGLE_REDIRECT_URI`: *(optional, for Google Drive OAuth)*
