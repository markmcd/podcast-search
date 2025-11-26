import os
import argparse
from pathlib import Path
import time
import concurrent.futures

from dotenv import load_dotenv
import feedparser
from google import genai
from google.genai import types
import requests

load_dotenv()


def setup_client():
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise ValueError("GOOGLE_API_KEY not found in .env file")
    return genai.Client(api_key=api_key)

def get_episodes(rss_url, limit=None):
    feed = feedparser.parse(rss_url)
    print(f"Found podcast: {feed.feed.title}")
    episodes = feed.entries
    if limit:
        episodes = episodes[:limit]
    return feed.feed, episodes

def download_audio(url, filename):
    print(f"Downloading {filename}...")
    response = requests.get(url, stream=True)
    response.raise_for_status()
    with open(filename, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)
    print(f"Downloaded {filename}")
    return filename

def upload_audio(client, audio_path):
    print(f"Uploading {audio_path}...")
    audio_file = client.files.upload(file=audio_path)
    
    while audio_file.state.name == "PROCESSING":
        time.sleep(1)
        audio_file = client.files.get(name=audio_file.name)
    
    if audio_file.state.name == "FAILED":
        raise Exception("Audio file processing failed")
    return audio_file

def generate_transcript(client, audio_file, model='gemini-2.5-flash-lite'):
    print(f"Transcribing with {model}...")
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_uri(
                        file_uri=audio_file.uri,
                        mime_type=audio_file.mime_type
                    ),
                    types.Part.from_text(text="Transcribe this audio. Output only the transcription. Do not include any obvious ad-reads or promotional segments in the transcription (if unsure, leave them in). Label the speakers.")
                ]
            )
        ]
    )
    return response.text

def validate_transcript(client, transcript):
    print("Validating transcript...")
    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash-lite',
            contents=[
                "You are a Quality Assurance system. Check the following podcast transcript for severe issues indicating a model failure. specifically look for:\n1. Infinite loops (repeated phrases/sentences over and over).\n2. Large sections of garbled text or gibberish.\n\nIgnore normal speech disfluencies or minor transcription errors.\n\nRespond ONLY with 'OK' if it passes, or 'BAD' if it fails.\n\nTranscript:\n",
                transcript
            ]
        )
        if 'BAD' in response.text.upper():
            print("Validation failed.")
            return False
        print("Validation passed.")
        return True
    except Exception as e:
        print(f"Validation error: {e}. Proceeding anyway.")
        return True

def create_or_get_store(client, store_name):
    for store in client.file_search_stores.list():
        if store.display_name == store_name:
            return store
    return client.file_search_stores.create(config={'display_name': store_name})

def get_existing_episodes(client, store_name):
    existing_episodes = set()
    for doc in client.file_search_stores.documents.list(parent=store_name):
        if doc.display_name:
            existing_episodes.add(doc.display_name)
    return existing_episodes

def process_episode(client, store_name, feed_info, ep, i, keep_temp, existing_episodes, validate=False):
    if ep.title in existing_episodes:
        print(f"Episode '{ep.title}' already exists in store. Skipping.")
        return

    print(f"Processing episode {i+1}: {ep.title}")
    
    # Find audio URL
    audio_url = None
    for link in ep.links:
        if link.get('type', '').startswith('audio/'):
            audio_url = link.href
            break
    
    if not audio_url:
        print(f"No audio link found for {ep.title}, skipping.")
        return

    audio_filename = f"episode_{i}.mp3"
    transcript_filename = f"transcript_{i}.txt"
    try:
        download_audio(audio_url, audio_filename)
        audio_file = upload_audio(client, audio_filename)

        models_to_try = ['gemini-2.5-flash-lite']
        if validate:
            models_to_try = ['gemini-2.5-flash-lite', 'gemini-2.5-flash', 'gemini-2.5-pro']

        transcript = None
        for model in models_to_try:
            try:
                transcript = generate_transcript(client, audio_file, model=model)
                if not validate:
                    break
                if validate_transcript(client, transcript):
                    break
                print(f"Transcript failed validation with {model}.")
                transcript = None
            except Exception as e:
                # TODO: This exception is too broad.
                print(f"Transcription failed with {model}: {e}")

        if not transcript:
            print(f"Failed to generate a valid transcript for {ep.title}")
            return
        
        with open(transcript_filename, 'w') as f:
            f.write(f"Title: {ep.title}\n")
            f.write(f"Podcast: {feed_info.title}\n")
            f.write(f"Date: {ep.get('published', '')}\n")
            f.write("\nTranscript:\n")
            f.write(transcript)
        
        print(f"Uploading transcript for {ep.title} to store...")
        
        # Prepare metadata
        metadata = [
            {'key': 'title', 'string_value': ep.title},
            {'key': 'podcast', 'string_value': feed_info.title},
        ]
        
        if 'link' in ep:
            metadata.append({'key': 'url', 'string_value': ep.link})
            
        # Thumbnail
        thumbnail_url = None
        if 'image' in ep and 'href' in ep.image:
            thumbnail_url = ep.image.href
        elif 'media_thumbnail' in ep and len(ep.media_thumbnail) > 0:
            thumbnail_url = ep.media_thumbnail[0]['url']
        
        if thumbnail_url:
            metadata.append({'key': 'thumbnail_url', 'string_value': thumbnail_url})

        # Date
        if 'published_parsed' in ep and ep.published_parsed:
            pub_date = ep.published_parsed
            metadata.append({'key': 'year', 'numeric_value': pub_date.tm_year})
            metadata.append({'key': 'month', 'numeric_value': pub_date.tm_mon})
            metadata.append({'key': 'day', 'numeric_value': pub_date.tm_mday})

        if 'tags' in ep:
            seen_tags = set()
            for tag in ep.tags:
                if tag.term not in seen_tags:
                    metadata.append({'key': 'tag', 'string_value': tag.term})
                    seen_tags.add(tag.term)

        op = client.file_search_stores.upload_to_file_search_store(
            file_search_store_name=store_name,
            file=transcript_filename,
            config={
                'custom_metadata': metadata,
                'display_name': ep.title
            }
        )
        
        while not op.done:
            time.sleep(2)
            op = client.operations.get(op)
        print(f"Uploaded {ep.title} to store.")

    except Exception as e:
        print(f"Error processing {ep.title}: {e}")
    finally:
        # Cleanup
        if not keep_temp:
            if os.path.exists(audio_filename):
                os.remove(audio_filename)
            if os.path.exists(transcript_filename):
                os.remove(transcript_filename)
        else:
            print(f"Keeping temporary files: {audio_filename}, {transcript_filename}")

def main():
    parser = argparse.ArgumentParser(description="Ingest podcast into Gemini File Search Store")
    parser.add_argument("rss_url", help="URL of the podcast RSS feed")
    parser.add_argument("--limit", type=int, default=0, help="Number of episodes to process (0 for all)")
    parser.add_argument("--store", default="Podcasts", help="Name of the File Search Store")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary audio and transcript files")
    parser.add_argument("--skip-validation", dest="validate", action="store_false", default=True, help="Skip validation of transcript and retrying with better models if needed (validation is on by default)")
    parser.add_argument("--workers", type=int, default=4, help="Number of parallel workers")
    args = parser.parse_args()

    client = setup_client()
    store = create_or_get_store(client, args.store)
    print(f"Using File Search Store: {store.name} ({store.display_name})")

    existing_episodes = get_existing_episodes(client, store.name)
    print(f"Found {len(existing_episodes)} existing episodes in store.")

    feed_info, episodes = get_episodes(args.rss_url, args.limit)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = []
        for i, ep in enumerate(episodes):
            if ep.title in existing_episodes:
                print(f"Episode '{ep.title}' already exists in store. Skipping.")
                continue
            
            futures.append(
                executor.submit(process_episode, client, store.name, feed_info, ep, i, args.keep_temp, existing_episodes, args.validate)
            )
        
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except Exception as e:
                print(f"An error occurred in a worker thread: {e}")

if __name__ == "__main__":
    main()
