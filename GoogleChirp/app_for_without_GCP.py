import os
import datetime
import random
from fastapi import FastAPI, File, UploadFile, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from celery import Celery
from pydub import AudioSegment
from google.cloud import speech

# ----------------------------
# Config
os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = 'CREDENTIALS_PATH.json'  # Update with your credentials path
CHUNK_LENGTH_MS = 50 * 1000  

# Celery setup
celery_app = Celery(
    "tasks",
    broker="redis://localhost:6379/0",
    backend="redis://localhost:6379/1",
    broker_connection_retry_on_startup=True
)

# FastAPI setup
fastapi_app = FastAPI()
templates = Jinja2Templates(directory="templates")
fastapi_app.mount("/static", StaticFiles(directory="static"), name="static")

# ----------------------------
# Utility functions
def generate_unique_filename():
    prefix = "HOAudio_"
    microseconds = datetime.datetime.now().microsecond
    random_string = ''.join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8))
    return f"{prefix}{microseconds}{random_string}"

def preprocess_audio_local(audio_path, target_sample_rate=16000):
    """
    Converts any audio file to mono WAV at target sample rate.
    """
    audio = AudioSegment.from_file(audio_path)
    audio = audio.set_channels(1).set_frame_rate(target_sample_rate)
    processed_path = f"{audio_path}.wav"
    audio.export(processed_path, format="wav")
    os.remove(audio_path)
    return processed_path

# ----------------------------
# Celery tasks
@celery_app.task
def process_transcription(audio_path, language_config="english"):
    try:
        if not os.path.exists(audio_path):
            return {"error": "Audio file not found"}
        
        processed_audio = preprocess_audio_local(audio_path)
        result = run_local_transcribe(processed_audio, language_config)

        if os.path.exists(processed_audio):
            os.remove(processed_audio)
        return result
    except Exception as e:
        return {"error": str(e)}

@celery_app.task
def process_georgian_transcription(audio_path):
    return process_transcription(audio_path, "georgian")

# ----------------------------
# FastAPI endpoints
@fastapi_app.post("/transcribe/")
async def transcribe_audio(file: UploadFile = File(...)):
    filename = generate_unique_filename() + file.filename
    audio_path = f"uploads_audios/{filename}"
    with open(audio_path, "wb") as f:
        f.write(await file.read())
    task = process_transcription.delay(audio_path, "english")
    return {"task_id": task.id, "message": "Transcription in progress."}

@fastapi_app.post("/transcribe-georgian/")
async def transcribe_georgian_audio(file: UploadFile = File(...)):
    filename = generate_unique_filename() + file.filename
    audio_path = f"uploads_audios/{filename}"
    with open(audio_path, "wb") as f:
        f.write(await file.read())
    task = process_georgian_transcription.delay(audio_path)
    return {"task_id": task.id, "message": "Georgian transcription in progress."}

@fastapi_app.get("/result/{task_id}")
async def get_result(task_id: str):
    result = celery_app.AsyncResult(task_id)
    if result.state == "PENDING":
        return {"status": "pending", "message": "Task is still in progress."}
    elif result.state == "SUCCESS":
        return {"status": "success", "result": result.result}
    else:
        return {"status": "failure", "message": result.info}

# ----------------------------
# Transcription logic for local chunks
def run_local_transcribe(audio_path, language_config="english"):
    """
    Splits the audio into ≤1-minute chunks, transcribes each,
    and merges the results into a single JSON output.
    """
    audio = AudioSegment.from_file(audio_path)
    client = speech.SpeechClient()
    results = []

    # Split audio into chunks
    for i in range(0, len(audio), CHUNK_LENGTH_MS):
        chunk = audio[i:i+CHUNK_LENGTH_MS]
        chunk_path = f"{audio_path}_chunk{i//CHUNK_LENGTH_MS}.wav"
        chunk.export(chunk_path, format="wav")

        # Read chunk content
        with open(chunk_path, "rb") as f:
            content = f.read()

        # Setup language config
        if language_config == "georgian":
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                language_code="ka-GE",
                enable_word_time_offsets=True,
                enable_word_confidence=True,
                enable_automatic_punctuation=True
            )
        else:
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                language_code="en-US",
                enable_word_time_offsets=True,
                enable_word_confidence=True,
                enable_automatic_punctuation=True
            )

        audio_obj = speech.RecognitionAudio(content=content)
        response = client.recognize(config=config, audio=audio_obj)

        # Parse results
        for result in response.results:
            for alt in result.alternatives:
                entry = {
                    "start_time": f"{alt.words[0].start_time.total_seconds()}s" if alt.words else "0.0s",
                    "end_time": f"{alt.words[-1].end_time.total_seconds()}s" if alt.words else "0.0s",
                    "language_code": language_config,
                    "confidence": alt.confidence,
                    "transcript": alt.transcript
                }
                results.append(entry)

        os.remove(chunk_path)

    if not results:
        return {"error": "No transcription results found"}

    return {"transcription": results}
