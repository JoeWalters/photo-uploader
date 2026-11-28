import os
import sys
import logging
import json
import argparse
import threading
import time
import uuid
import hmac
from urllib.parse import urlparse
from pathlib import Path
from werkzeug.utils import secure_filename
from flask import Flask, request, redirect, render_template, url_for, send_from_directory, flash, jsonify
from datetime import datetime
from logging.handlers import RotatingFileHandler

try:
    from PIL import Image, ExifTags
except ImportError:
    sys.stderr.write(
        "Pillow is not installed; install the pinned dependencies from requirements.txt "
        "(see README.md) before starting the app.\n"
    )
    sys.exit(1)

# Setup logging
LOG_DIR = Path(__file__).parent / 'logs'   # /app/logs in the image (mounted); ./logs locally
LOG_FORMAT = '%(asctime)s - %(levelname)s - %(message)s'
_handlers = [logging.StreamHandler()]      # Docker/user sees this on stdout
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _handlers.append(RotatingFileHandler(
        LOG_DIR / 'photo_uploader.log', maxBytes=5_000_000, backupCount=3))
except OSError as e:                       # read-only mount: keep serving, log to stdout only
    print(f"warning: cannot write {LOG_DIR}/photo_uploader.log ({e}); logging to stdout only",
          file=sys.stderr)

logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, handlers=_handlers)
logger = logging.getLogger(__name__)

def get_actual_upload_folder(config_folder_path):
    """Determine the actual upload folder path, considering Docker environment."""
    # If we're in Docker (detected by /app/uploads existing), always use that
    if os.path.exists('/app/uploads') and os.path.isdir('/app/uploads'):
        return '/app/uploads'
    
    # For development, resolve relative paths relative to the script location
    if config_folder_path.startswith('./'):
        script_dir = Path(__file__).parent
        return str(script_dir / config_folder_path[2:])
    
    # Otherwise, expand user paths like ~/photo_uploads
    return os.path.expanduser(config_folder_path)

def get_app_version():
    """Get application version from version.txt file (created during Docker build)"""
    version_file = Path(__file__).parent / 'version.txt'
    try:
        if version_file.exists():
            with open(version_file, 'r') as f:
                version = f.read().strip()
                return version if version and version != 'unknown' else None
    except Exception as e:
        logger.debug(f"Could not read version file: {e}")
    
    # Fallback for development/non-Docker environments
    # Try to get version from environment variable (can be set in docker-compose)
    env_version = os.environ.get('APP_VERSION')
    if env_version:
        return env_version
    
    # If running in development, return a dev indicator
    return "dev" if not os.path.exists('/app/version.txt') else None

def load_config():
    """Load configuration from config/config.json file"""
    config_file = Path(__file__).parent / 'config' / 'config.json'
    
    # Default configuration
    default_config = {
        "server": {
            "host": "0.0.0.0",
            "port": 5001,
            "debug": False
        },
        "upload": {
            "folder": "./uploads",
            "max_file_size_mb": 100,
            "allowed_extensions": ["png", "jpg", "jpeg", "gif", "webp"],
            "batch_size": 50,
            "duplicate_handling": "timestamp"
        },
        "image_processing": {
            "max_width": 1920,
            "max_height": 1080,
            "auto_rotate": True,
            "optimize": True,
            "quality": 85
        }
    }
    
    try:
        if config_file.exists():
            with open(config_file, 'r') as f:
                file_config = json.load(f)
            
            # Merge with defaults (file config overrides defaults)
            config = default_config.copy()
            if 'server' in file_config:
                config['server'].update(file_config['server'])
            if 'upload' in file_config:
                config['upload'].update(file_config['upload'])
            if 'image_processing' in file_config:
                config['image_processing'].update(file_config['image_processing'])
                
            logger.info("Configuration loaded from config/config.json")
            return config
        else:
            # Try to create default config file
            try:
                config_file.parent.mkdir(exist_ok=True)
                with open(config_file, 'w') as f:
                    json.dump(default_config, f, indent=4)
                logger.info("Created default config/config.json")
            except (IOError, PermissionError) as e:
                logger.warning(f"Could not create config file: {e}")
                logger.info("Using default configuration (config file will be read-only)")
            return default_config
            
    except (json.JSONDecodeError, IOError, PermissionError) as e:
        # Say exactly which file is unusable and what is being used instead: a
        # silent fall back to defaults loses the user's folder, port and limits.
        logger.error(
            f"CONFIG FILE UNUSABLE: {config_file} could not be read ({e.__class__.__name__}: {e}). "
            "Falling back to DEFAULT settings for this run — fix or delete that file to silence this."
        )
        return default_config

def parse_command_line_args(config):
    """Parse command line arguments and override config settings"""
    parser = argparse.ArgumentParser(description='Photo Uploader Server')
    parser.add_argument('--upload-folder', help='Upload folder path')
    parser.add_argument('--port', type=int, help='Port to run server on')
    parser.add_argument('--host', help='Host to bind to')
    parser.add_argument('--debug', action='store_true', help='Enable debug mode')
    parser.add_argument('--max-file-size', type=int, help='Maximum file size in MB')
    
    args = parser.parse_args()
    
    # Override config with environment variables first (Docker support)
    env_upload_folder = os.environ.get('UPLOAD_FOLDER')
    env_port = os.environ.get('PORT')
    env_host = os.environ.get('HOST')
    env_debug = os.environ.get('DEBUG', '').lower() in ('true', '1', 'yes')
    env_max_file_size = os.environ.get('MAX_FILE_SIZE')
    
    if env_upload_folder:
        config['upload']['folder'] = env_upload_folder
    if env_port:
        try:
            config['server']['port'] = int(env_port)
        except ValueError:
            logger.warning(f"Invalid PORT environment variable: {env_port}")
    if env_host:
        config['server']['host'] = env_host
    if env_debug:
        config['server']['debug'] = True
    if env_max_file_size:
        try:
            config['upload']['max_file_size_mb'] = int(env_max_file_size)
        except ValueError:
            logger.warning(f"Invalid MAX_FILE_SIZE environment variable: {env_max_file_size}")
    
    # Override config with command line arguments (highest priority)
    if args.upload_folder:
        config['upload']['folder'] = args.upload_folder
    if args.port:
        config['server']['port'] = args.port
    if args.host:
        config['server']['host'] = args.host
    if args.debug:
        config['server']['debug'] = True
    if args.max_file_size:
        config['upload']['max_file_size_mb'] = args.max_file_size
    
    return config

def save_config_to_file(config):
    """Save configuration back to config file, atomically.

    Writing in place truncates first, so a crash or a full disk leaves an
    unparseable config that load_config() silently replaces with defaults. Write
    a sibling temp file, fsync it, then swap it in.
    """
    config_file = Path(__file__).parent / 'config' / 'config.json'
    tmp_file = config_file.with_name(config_file.name + '.tmp')
    try:
        with open(tmp_file, 'w') as f:
            json.dump(config, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, config_file)
        return True
    except (IOError, OSError) as e:
        logger.error(f"Failed to save config: {e}")
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except OSError:
            logger.warning(f"Could not remove temporary config file {tmp_file}")
        return False

# Load and parse configuration
config = load_config()
config = parse_command_line_args(config)

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or os.urandom(32)

# Configure Flask app from config
upload_folder = get_actual_upload_folder(config['upload']['folder'])
logger.info(f"Upload folder determined: {upload_folder}")

app.config['UPLOAD_FOLDER'] = upload_folder
app.config['MAX_HEIGHT'] = config['image_processing']['max_height']
app.config['MAX_WIDTH'] = config['image_processing']['max_width']
app.config['MAX_CONTENT_LENGTH'] = config['upload']['max_file_size_mb'] * 1024 * 1024
app.config['ALLOWED_EXTENSIONS'] = set(config['upload']['allowed_extensions'])
app.config['AUTO_ROTATE'] = config['image_processing']['auto_rotate']
app.config['OPTIMIZE'] = config['image_processing']['optimize']
app.config['QUALITY'] = config['image_processing']['quality']
app.config['DUPLICATE_HANDLING'] = config['upload'].get('duplicate_handling', 'timestamp')

# Store config globally for settings updates
app.config['APP_CONFIG'] = config

# Get and store application version
app_version = get_app_version()
app.config['APP_VERSION'] = app_version

# Optional HTTP Basic authentication (off by default). Enabled only when BOTH
# APP_USER and APP_PASSWORD are set and non-empty; if exactly one is set we log
# a warning naming the missing one and stay disabled. Env-only: there is no
# config.json key for credentials.
auth_user = os.environ.get('APP_USER')
auth_pass = os.environ.get('APP_PASSWORD')
auth_enabled = bool(auth_user and auth_pass)
if auth_enabled:
    logger.info("HTTP Basic authentication ENABLED (APP_USER/APP_PASSWORD set)")
elif auth_user or auth_pass:
    missing = 'APP_PASSWORD' if auth_user else 'APP_USER'
    logger.warning(
        f"HTTP Basic authentication DISABLED: {missing} environment variable is not set; "
        "auth stays off until both APP_USER and APP_PASSWORD are set"
    )
else:
    logger.info("HTTP Basic authentication DISABLED (APP_USER/APP_PASSWORD not set)")


def _unauthorized():
    """401 challenge for unauthenticated requests when auth is enabled."""
    return ('Authentication required', 401, {
        'WWW-Authenticate': 'Basic realm="photo-uploader"',
        'Content-Type': 'text/plain; charset=utf-8'
    })


@app.before_request
def require_basic_auth():
    """Gate every route with HTTP Basic auth when APP_USER/APP_PASSWORD are set."""
    if not auth_enabled:
        return None
    auth = request.authorization
    if auth is None or auth.username is None or auth.password is None:
        return _unauthorized()
    # compare_digest needs bytes; str raises TypeError on non-ASCII credentials.
    if not (hmac.compare_digest(auth.username.encode('utf-8'), auth_user.encode('utf-8')) and
            hmac.compare_digest(auth.password.encode('utf-8'), auth_pass.encode('utf-8'))):
        return _unauthorized()
    return None


@app.before_request
def same_origin_only():
    """Reject cross-site state-changing requests.

    This app has no cookies, so SameSite cannot help: a form POST from any page the
    user happens to visit is authorised by network position alone. Compare the
    Origin/Referer against the Host the request actually arrived on, and
    deliberately allow requests that send neither so curl and the compose
    healthcheck keep working.
    """
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    origin = request.headers.get('Origin') or request.headers.get('Referer')
    if not origin:
        return None                      # CLI/healthcheck: no browser, no forgery
    try:
        host = urlparse(origin).netloc
    except ValueError:
        host = ''
    if host != request.host:
        logger.warning(f"Blocked cross-site {request.method} {request.path} from {origin}")
        return "Cross-site request blocked", 403
    return None

# Global dictionary to track batch upload progress
batch_upload_status = {}

# Template context processor to make version available in all templates
@app.context_processor
def inject_version():
    return {
        'app_version': app.config.get('APP_VERSION'),
        'version_display': f"v{app.config.get('APP_VERSION')}" if app.config.get('APP_VERSION') else None
    }

# Ensure the upload folder exists
try:
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    
    # Test if we can write to the upload folder
    test_file = os.path.join(app.config['UPLOAD_FOLDER'], '.write_test')
    try:
        with open(test_file, 'w') as f:
            f.write('test')
        os.remove(test_file)
        logger.info(f"Upload folder ready: {app.config['UPLOAD_FOLDER']}")
    except (IOError, PermissionError) as e:
        logger.error(f"Upload folder is not writable: {e}")
        logger.error(f"Please check permissions on: {app.config['UPLOAD_FOLDER']}")
        sys.exit(1)
        
except Exception as e:
    logger.error(f"Failed to create upload folder: {e}")
    logger.error("This is usually a permissions issue. In Docker, ensure volumes are mounted correctly.")
    sys.exit(1)

def allowed_file(filename):
    """Check if the file extension is allowed."""
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']

def resize_image(image_path):
    """Fit an image within the configured maximum dimensions without degrading it.

    - Nothing to do (already fits, no rotation needed): the bytes the user sent are
      kept, metadata included — no silent re-encode.
    - Animated images are rebuilt frame by frame (Pillow writes only the current
      frame unless save_all is passed, which is how GIFs used to lose animation).
    - `quality` is applied to lossy formats only, never to PNG.
    - The new bytes are written beside the target and swapped in with os.replace(),
      so a failed save can never leave a half-written photo behind.
    """
    tmp_path = image_path + '.tmp'
    try:
        with Image.open(image_path) as img:
            image_format = img.format
            if not image_format:
                raise ValueError(f"Unrecognised image format for {os.path.basename(image_path)}")

            # Correct the orientation based on EXIF data if enabled
            orientation = 1
            if app.config['AUTO_ROTATE']:
                try:
                    exif = img.getexif()
                    if exif is not None:
                        # 274 is the standard EXIF orientation tag
                        orientation = exif.get(274, 1)
                except (AttributeError, KeyError, IndexError) as e:
                    logger.debug(f"EXIF orientation correction failed for {image_path}: {e}")

            needs_rotate = orientation in (3, 6, 8)
            max_size = (app.config['MAX_WIDTH'], app.config['MAX_HEIGHT'])
            needs_resize = img.width > max_size[0] or img.height > max_size[1]

            if not needs_rotate and not needs_resize:
                # Already within the limits: leave the user's file untouched.
                return

            if needs_rotate:
                if orientation == 3:
                    img = img.rotate(180, expand=True)
                elif orientation == 6:
                    img = img.rotate(270, expand=True)
                elif orientation == 8:
                    img = img.rotate(90, expand=True)

            original_size = img.size
            is_animated = getattr(img, 'is_animated', False) and getattr(img, 'n_frames', 1) > 1

            save_kwargs = {}
            if image_format in ('JPEG', 'WEBP'):
                save_kwargs['quality'] = app.config['QUALITY']
            if app.config['OPTIMIZE']:
                save_kwargs['optimize'] = True

            if is_animated:
                # Rebuild the frame list, resizing each frame, then save them all.
                frames = []
                for frame_index in range(img.n_frames):
                    img.seek(frame_index)
                    frame = img.copy()
                    frame.thumbnail(max_size, Image.Resampling.LANCZOS)
                    frames.append(frame)
                save_kwargs.update({
                    'save_all': True,
                    'append_images': frames[1:],
                    'duration': img.info.get('duration', 100),
                    'loop': img.info.get('loop', 0),
                })
                target = frames[0]
            else:
                img.thumbnail(max_size, Image.Resampling.LANCZOS)
                target = img

            # Write beside the target, then swap: never a partially written photo.
            target.save(tmp_path, format=image_format, **save_kwargs)
            os.replace(tmp_path, image_path)

            new_size = target.size
            if original_size != new_size:
                logger.info(f"Resized image {os.path.basename(image_path)} from {original_size} to {new_size}")

    except Exception as e:
        logger.error(f"Failed to resize image {image_path}: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            logger.warning(f"Could not remove temporary file {tmp_path}")
        raise

def get_image_metadata(file_path):
    """Retrieve metadata for an image file."""
    try:
        stat = os.stat(file_path)
        file_size = stat.st_size
        mod_time = stat.st_mtime
        
        # Try to get image dimensions
        width, height = None, None
        try:
            with Image.open(file_path) as img:
                width, height = img.size
        except Exception as e:
            logger.debug(f"Could not get image dimensions for {file_path}: {e}")
        
        return {
            "name": os.path.basename(file_path),
            "mod_time": datetime.fromtimestamp(mod_time),
            "size": file_size,
            "size_mb": round(file_size / (1024 * 1024), 2),
            "width": width,
            "height": height
        }
    except OSError as e:
        logger.error(f"Failed to get metadata for {file_path}: {e}")
        return {
            "name": os.path.basename(file_path),
            "mod_time": datetime.fromtimestamp(0),
            "size": 0,
            "size_mb": 0,
            "width": None,
            "height": None
        }

@app.route('/')
def index():
    """Main route for the image gallery."""
    try:
        if not os.path.exists(app.config['UPLOAD_FOLDER']):
            flash('Upload folder does not exist. Please check settings.', 'error')
            return render_template('index.html', images=[], sort_by='date', sort_order='desc')
        
        files = os.listdir(app.config['UPLOAD_FOLDER'])
        images = [file for file in files if allowed_file(file)]
        sort_by = request.args.get('sort_by', 'date')  # Default sort by date
        sort_order = request.args.get('sort_order', 'desc')  # Default order is newest first
        
        image_metadata = []
        for image in images:
            try:
                metadata = get_image_metadata(os.path.join(app.config['UPLOAD_FOLDER'], image))
                image_metadata.append(metadata)
            except Exception as e:
                logger.error(f"Failed to get metadata for {image}: {e}")
                continue

        if sort_by == 'date':
            reverse_order = sort_order == 'desc'
            image_metadata.sort(key=lambda x: x['mod_time'], reverse=reverse_order)
        elif sort_by == 'name':
            reverse_order = sort_order == 'desc'
            image_metadata.sort(key=lambda x: x['name'].lower(), reverse=reverse_order)
        elif sort_by == 'size':
            reverse_order = sort_order == 'desc'
            image_metadata.sort(key=lambda x: x['size'], reverse=reverse_order)
        elif sort_by == 'dimensions':
            reverse_order = sort_order == 'desc'
            # Sort by total pixel count (width * height)
            image_metadata.sort(key=lambda x: (x['width'] or 0) * (x['height'] or 0), reverse=reverse_order)
        elif sort_by == 'aspect':
            reverse_order = sort_order == 'desc'
            # Sort by aspect ratio (width/height)
            image_metadata.sort(key=lambda x: (x['width'] or 1) / (x['height'] or 1) if x['width'] and x['height'] else 0, reverse=reverse_order)

        return render_template('index.html', images=image_metadata, sort_by=sort_by, sort_order=sort_order)
    
    except Exception as e:
        logger.error(f"Error in index route: {e}")
        flash('An error occurred while loading the gallery.', 'error')
        return render_template('index.html', images=[], sort_by='date', sort_order='desc')

@app.route('/upload', methods=['POST'])
def upload_file():
    """Route for uploading images."""
    try:
        if 'files' not in request.files:
            return jsonify({"error": "No file part in request"}), 400

        files = request.files.getlist('files')
        if not files or all(file.filename == '' for file in files):
            return jsonify({"error": "No files selected"}), 400

        # Process the files (now always a manageable batch size from client)
        uploaded, skipped, errors = process_files_batch(files)

        # One response shape: the client renders these counts, so a rejected file
        # has to be distinguishable from an accepted one.
        return jsonify({
            "uploaded": uploaded,
            "skipped": skipped,
            "errors": errors,
            "total": len(files)
        })

    except Exception as e:
        logger.error(f"Unexpected error in upload: {e}")
        return jsonify({"error": "Upload failed"}), 500

def handle_batch_upload(files, batch_size=50):
    """Handle batch upload for large number of files."""
    try:
        total_files = len(files)
        total_batches = (total_files + batch_size - 1) // batch_size  # Ceiling division
        
        # Generate unique batch ID for tracking
        batch_id = str(uuid.uuid4())
        
        # Initialize batch status
        batch_upload_status[batch_id] = {
            'total_files': total_files,
            'total_batches': total_batches,
            'current_batch': 0,
            'uploaded': 0,
            'skipped': 0,
            'errors': 0,
            'completed': False,
            'start_time': datetime.now(),
            'status': 'processing'
        }
        
        logger.info(f"Starting batch upload {batch_id}: {total_files} files in {total_batches} batches")
        
        # Start batch processing in background thread for large uploads
        if total_files > batch_size * 2:  # Use background processing for very large uploads
            thread = threading.Thread(target=process_batch_background, args=(batch_id, files, batch_size))
            thread.daemon = True
            thread.start()
            
            # Return immediately with batch tracking info
            flash(f"Large batch upload started ({total_files} files). Processing in background...", "info")
            return render_template('batch_progress.html', batch_id=batch_id, total_files=total_files)
        else:
            # Process synchronously for moderate batches
            return process_batch_synchronous(batch_id, files, batch_size)
        
    except Exception as e:
        logger.error(f"Error in batch upload: {e}")
        flash("An error occurred during batch upload", "error")
        return redirect(url_for('index'))

def process_batch_synchronous(batch_id, files, batch_size):
    """Process batch upload synchronously."""
    try:
        status = batch_upload_status[batch_id]
        total_batches = status['total_batches']
        
        # Process files in batches
        for batch_num in range(total_batches):
            start_idx = batch_num * batch_size
            end_idx = min(start_idx + batch_size, len(files))
            batch_files = files[start_idx:end_idx]
            
            logger.info(f"Processing batch {batch_num + 1}/{total_batches} ({len(batch_files)} files)")
            
            # Update status
            status['current_batch'] = batch_num + 1
            
            # Process this batch
            uploaded, skipped, errors = process_files_batch(batch_files)
            status['uploaded'] += uploaded
            status['skipped'] += skipped
            status['errors'] += errors
        
        # Mark as completed
        status['completed'] = True
        status['status'] = 'completed'
        status['end_time'] = datetime.now()
        
        # Provide comprehensive feedback
        if status['uploaded'] > 0:
            flash(f"Batch upload completed: {status['uploaded']} file(s) uploaded successfully", "success")
        if status['skipped'] > 0:
            flash(f"Skipped {status['skipped']} file(s) (invalid type or name)", "warning")
        if status['errors'] > 0:
            flash(f"Failed to upload {status['errors']} file(s)", "error")
            
        logger.info(f"Batch upload {batch_id} completed: {status['uploaded']} uploaded, {status['skipped']} skipped, {status['errors']} errors")
        
        # Clean up status after a delay (in background)
        threading.Timer(300, lambda: batch_upload_status.pop(batch_id, None)).start()
        
        return redirect(url_for('index'))
        
    except Exception as e:
        logger.error(f"Error in synchronous batch processing: {e}")
        if batch_id in batch_upload_status:
            batch_upload_status[batch_id]['status'] = 'error'
            batch_upload_status[batch_id]['completed'] = True
        flash("An error occurred during batch upload", "error")
        return redirect(url_for('index'))

def process_batch_background(batch_id, files, batch_size):
    """Process batch upload in background thread."""
    try:
        status = batch_upload_status[batch_id]
        total_batches = status['total_batches']
        
        # Process files in batches
        for batch_num in range(total_batches):
            start_idx = batch_num * batch_size
            end_idx = min(start_idx + batch_size, len(files))
            batch_files = files[start_idx:end_idx]
            
            logger.info(f"Background processing batch {batch_num + 1}/{total_batches} ({len(batch_files)} files)")
            
            # Update status
            status['current_batch'] = batch_num + 1
            
            # Process this batch
            uploaded, skipped, errors = process_files_batch(batch_files)
            status['uploaded'] += uploaded
            status['skipped'] += skipped
            status['errors'] += errors
            
            # Small delay to prevent overwhelming the system
            time.sleep(0.1)
        
        # Mark as completed
        status['completed'] = True
        status['status'] = 'completed'
        status['end_time'] = datetime.now()
            
        logger.info(f"Background batch upload {batch_id} completed: {status['uploaded']} uploaded, {status['skipped']} skipped, {status['errors']} errors")
        
        # Clean up status after 5 minutes
        threading.Timer(300, lambda: batch_upload_status.pop(batch_id, None)).start()
        
    except Exception as e:
        logger.error(f"Error in background batch processing: {e}")
        if batch_id in batch_upload_status:
            batch_upload_status[batch_id]['status'] = 'error'
            batch_upload_status[batch_id]['completed'] = True

def process_upload_batch(files):
    """Process a batch of files (legacy method for backward compatibility)."""
    uploaded, skipped, errors = process_files_batch(files)
    
    # Provide feedback to user
    if uploaded > 0:
        flash(f"Successfully uploaded {uploaded} file(s)", "success")
    if skipped > 0:
        flash(f"Skipped {skipped} file(s) (invalid type or name)", "warning")
    if errors > 0:
        flash(f"Failed to upload {errors} file(s)", "error")

    return redirect(url_for('index'))

def process_files_batch(files):
    """Process a batch of files and return counts."""
    uploaded_count = 0
    skipped_count = 0
    error_count = 0

    for file in files:
        if file and file.filename != '':
            original_filename = file.filename
            
            if not allowed_file(original_filename):
                logger.warning(f"File type not allowed: {original_filename}")
                skipped_count += 1
                continue
            
            # Split the extension off first: secure_filename() decodes to ASCII and drops
            # everything else, so an all-non-ASCII name collapses to just its extension
            # ('写真.png' -> 'png') and the stored file loses its type.
            stem, ext = os.path.splitext(original_filename)
            ext = ext.lower()
            safe_stem = secure_filename(stem)
            if not safe_stem:
                safe_stem = f"photo_{uuid.uuid4().hex[:12]}"
                logger.info(f"Generated name '{safe_stem}{ext}' for '{original_filename}'")
            filename = f"{safe_stem}{ext}"
            if secure_filename(filename) != filename:
                logger.warning(
                    f"Rejected upload: name could not be sanitised to a stable ASCII name: {original_filename}"
                )
                skipped_count += 1
                continue
            
            try:
                # Generate unique filename to ensure no overwrites
                base_name, ext = os.path.splitext(filename)
                unique_filename = filename
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                
                # Check if file exists and handle duplicates based on config
                if os.path.exists(file_path):
                    duplicate_handling = app.config.get('DUPLICATE_HANDLING', 'timestamp')
                    
                    if duplicate_handling == 'timestamp':
                        # Create unique filename with timestamp
                        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]  # Include milliseconds
                        unique_filename = f"{base_name}_{timestamp}{ext}"
                        file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                        
                        # If timestamp version still exists, add counter (very unlikely)
                        counter = 1
                        while os.path.exists(file_path) and counter <= 100:
                            unique_filename = f"{base_name}_{timestamp}_{counter}{ext}"
                            file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                            counter += 1
                        
                        if counter > 100:
                            logger.error(f"Unable to create unique filename for {original_filename}")
                            error_count += 1
                            continue  # Skip this file
                            
                    elif duplicate_handling == 'counter':
                        # Use simple counter approach
                        counter = 1
                        while os.path.exists(file_path) and counter <= 1000:
                            unique_filename = f"{base_name}_{counter}{ext}"
                            file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                            counter += 1
                        
                        if counter > 1000:
                            logger.error(f"Too many duplicate files for {original_filename}")
                            error_count += 1
                            continue  # Skip this file
                    
                    else:  # 'overwrite' or unknown
                        logger.warning(f"File {filename} already exists and will be overwritten")
                    
                    if unique_filename != filename:
                        logger.info(f"Preventing overwrite: {filename} -> {unique_filename}")
                
                # Save the file
                file.save(file_path)
                logger.info(f"Successfully saved: {unique_filename}")
                
                # Resize the image
                resize_image(file_path)
                uploaded_count += 1
                
            except Exception as e:
                logger.error(f"Failed to upload {original_filename}: {e}")
                error_count += 1
                # Clean up partially uploaded file
                if os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except:
                        pass

    return uploaded_count, skipped_count, error_count

@app.route('/delete/<filename>', methods=['POST'])
def delete_file(filename):
    """Route for deleting an image."""
    try:
        # Sanitize filename to prevent path traversal
        safe_filename = secure_filename(filename)
        if not safe_filename or safe_filename != filename:
            logger.warning(f"Attempted to delete file with unsafe name: {filename}")
            flash("Invalid filename", "error")
            return redirect(url_for('index'))
        
        file_path = os.path.join(app.config['UPLOAD_FOLDER'], safe_filename)
        
        # Ensure the file path is within the upload folder
        if not file_path.startswith(os.path.abspath(app.config['UPLOAD_FOLDER'])):
            logger.warning(f"Attempted path traversal with filename: {filename}")
            flash("Invalid file path", "error")
            return redirect(url_for('index'))
        
        if os.path.exists(file_path):
            os.remove(file_path)
            logger.info(f"Deleted file: {safe_filename}")
            flash(f"File '{safe_filename}' deleted successfully", "success")
        else:
            flash(f"File '{safe_filename}' not found", "error")
            
        return redirect(url_for('index'))
        
    except Exception as e:
        logger.error(f"Error deleting file {filename}: {e}")
        flash("An error occurred while deleting the file", "error")
        return redirect(url_for('index'))

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    """Route to serve uploaded images."""
    try:
        # Sanitize filename to prevent path traversal
        safe_filename = secure_filename(filename)
        if not safe_filename or safe_filename != filename:
            logger.warning(f"Attempted to access file with unsafe name: {filename}")
            return "Invalid filename", 400

        # Serve only the types the gallery lists: a photo directory on a real
        # share also holds sidecars and OS files, and this route must not hand
        # those out by name.
        if not allowed_file(safe_filename):
            logger.warning(f"Attempted to access non-image file: {filename}")
            return "Not found", 404

        return send_from_directory(app.config['UPLOAD_FOLDER'], safe_filename)
    except Exception as e:
        logger.error(f"Error serving file {filename}: {e}")
        return "File not found", 404

@app.route('/settings', methods=['GET', 'POST'])
def settings():
    """Route for updating application settings."""
    error_messages = []
    success_messages = []

    if request.method == 'POST':
        try:
            current_config = app.config['APP_CONFIG']

            # Validate everything first and change nothing. Nothing in this block
            # touches app.config or current_config: a form with one bad field must
            # leave the running app exactly as it was.
            pending_config = {}      # nested config.json updates
            pending_app = {}         # app.config updates, applied only after the write
            folder_message = None
            size_limit_changed = False

            new_folder = request.form.get('upload_folder', '').strip()
            new_extensions = request.form.get('allowed_extensions', '').strip()
            max_height = request.form.get('max_height', '').strip()
            max_width = request.form.get('max_width', '').strip()
            max_file_size = request.form.get('max_file_size_mb', '').strip()
            batch_size = request.form.get('batch_size', '').strip()

            # Validate Upload Folder
            if new_folder:
                try:
                    actual_folder = get_actual_upload_folder(new_folder)
                    # Check writability without creating anything yet.
                    probe = actual_folder
                    while not os.path.isdir(probe) and os.path.dirname(probe) != probe:
                        probe = os.path.dirname(probe)
                    if os.path.isdir(actual_folder) and not os.access(actual_folder, os.W_OK):
                        error_messages.append("Upload folder is not writable")
                    elif not os.access(probe, os.W_OK):
                        error_messages.append("Upload folder is not writable")
                    else:
                        pending_app['UPLOAD_FOLDER'] = actual_folder
                        pending_config.setdefault('upload', {})['folder'] = new_folder
                        if actual_folder != os.path.expanduser(new_folder):
                            folder_message = f"Upload folder updated (Docker mode: {actual_folder})"
                        else:
                            folder_message = "Upload folder updated successfully"
                except Exception as e:
                    error_messages.append(f"Error with upload folder: {str(e)}")

            # Validate Allowed Extensions
            if new_extensions:
                try:
                    new_extensions_list = [ext.strip().lower() for ext in new_extensions.split(',') if ext.strip()]
                    if not new_extensions_list:
                        raise ValueError("No valid extensions provided.")

                    pending_app['ALLOWED_EXTENSIONS'] = set(new_extensions_list)
                    pending_config.setdefault('upload', {})['allowed_extensions'] = new_extensions_list
                    success_messages.append("Allowed extensions updated successfully")
                except Exception as e:
                    error_messages.append(f"Error with allowed extensions: {str(e)}")

            # Validate Height and Width
            try:
                if max_height:
                    height_val = int(max_height)
                    if height_val > 0:
                        pending_app['MAX_HEIGHT'] = height_val
                        pending_config.setdefault('image_processing', {})['max_height'] = height_val
                        size_limit_changed = True
                    else:
                        error_messages.append("Height must be a positive integer.")

                if max_width:
                    width_val = int(max_width)
                    if width_val > 0:
                        pending_app['MAX_WIDTH'] = width_val
                        pending_config.setdefault('image_processing', {})['max_width'] = width_val
                        size_limit_changed = True
                    else:
                        error_messages.append("Width must be a positive integer.")

                if max_file_size:
                    size_val = int(max_file_size)
                    if size_val > 0:
                        pending_app['MAX_CONTENT_LENGTH'] = size_val * 1024 * 1024
                        pending_config.setdefault('upload', {})['max_file_size_mb'] = size_val
                        size_limit_changed = True
                    else:
                        error_messages.append("File size must be a positive integer.")

                if batch_size:
                    batch_val = int(batch_size)
                    if batch_val > 0:
                        pending_config.setdefault('upload', {})['batch_size'] = batch_val
                        size_limit_changed = True
                    else:
                        error_messages.append("Batch size must be a positive integer.")

                if size_limit_changed:
                    success_messages.append("Size limits updated successfully")

            except ValueError:
                error_messages.append("Height, width, file size, and batch size must be valid integers.")

            # Persist first, apply second: if the file cannot be written, the app
            # keeps behaving exactly as the file says it should.
            if pending_app or pending_config:
                if error_messages:
                    # Report only what went wrong; nothing has been applied.
                    success_messages = []
                else:
                    merged_config = json.loads(json.dumps(current_config))
                    for section, values in pending_config.items():
                        merged_config.setdefault(section, {}).update(values)

                    def _apply():
                        app.config.update(pending_app)
                        current_config.clear()
                        current_config.update(merged_config)
                        if folder_message:
                            success_messages.append(folder_message)
                            logger.info(f"Upload folder changed to: {pending_app['UPLOAD_FOLDER']}")

                    # Create the folder before the write, not after: a creation
                    # failure then leaves config.json untouched (an empty new
                    # directory is harmless), instead of a persisted setting the
                    # running app never applied.
                    folder_ready = True
                    if 'UPLOAD_FOLDER' in pending_app:
                        try:
                            os.makedirs(pending_app['UPLOAD_FOLDER'], exist_ok=True)
                        except OSError as e:
                            folder_ready = False
                            success_messages = []
                            error_messages.append(f"Error with upload folder: {str(e)}")

                    if folder_ready and save_config_to_file(merged_config):
                        _apply()
                        success_messages.append("Settings saved to config/config.json")
                    elif folder_ready:
                        success_messages = []
                        error_messages.append("Failed to save settings to configuration file")

            # Flash messages
            for msg in success_messages:
                flash(msg, 'success')
            for msg in error_messages:
                flash(msg, 'error')

            if not error_messages:
                return redirect(url_for('settings'))

        except Exception as e:
            logger.error(f"Error updating settings: {e}")
            flash("An unexpected error occurred while updating settings", "error")

    # Get current settings
    current_folder = app.config['APP_CONFIG']['upload']['folder']
    current_extensions = ', '.join(sorted(app.config['ALLOWED_EXTENSIONS']))
    max_height = app.config['MAX_HEIGHT']
    max_width = app.config['MAX_WIDTH']
    max_file_size_mb = app.config.get('MAX_CONTENT_LENGTH', 10485760) // (1024 * 1024)
    batch_size = app.config['APP_CONFIG']['upload'].get('batch_size', 50)
    
    return render_template(
        'settings.html',
        current_folder=current_folder,
        current_extensions=current_extensions,
        max_height=max_height,
        max_width=max_width,
        max_file_size_mb=max_file_size_mb,
        batch_size=batch_size,
        error_messages=error_messages
    )

@app.route('/batch-status/<batch_id>')
def batch_status(batch_id):
    """API endpoint to get batch upload status"""
    if batch_id not in batch_upload_status:
        return jsonify({'error': 'Batch not found'}), 404
    
    status = batch_upload_status[batch_id].copy()
    
    # Convert datetime objects to strings for JSON serialization
    if 'start_time' in status:
        status['start_time'] = status['start_time'].isoformat()
    if 'end_time' in status:
        status['end_time'] = status['end_time'].isoformat()
    
    # Calculate progress percentage
    if status['total_batches'] > 0:
        status['progress_percent'] = (status['current_batch'] / status['total_batches']) * 100
    else:
        status['progress_percent'] = 0
    
    return jsonify(status)

@app.route('/batch-progress/<batch_id>')
def batch_progress_page(batch_id):
    """Page to show batch upload progress"""
    if batch_id not in batch_upload_status:
        flash("Batch upload not found or expired", "error")
        return redirect(url_for('index'))
    
    status = batch_upload_status[batch_id]
    return render_template('batch_progress.html', batch_id=batch_id, status=status)

@app.route('/config')
def get_config():
    """API endpoint to get current configuration"""
    return jsonify({
        'batch_size': app.config['APP_CONFIG']['upload'].get('batch_size', 50),
        'max_file_size_mb': app.config['APP_CONFIG']['upload'].get('max_file_size_mb', 10),
        'allowed_extensions': app.config['APP_CONFIG']['upload'].get('allowed_extensions', [])
    })

@app.route('/version')
def version():
    """API endpoint to get application version"""
    version_info = {
        'version': app.config.get('APP_VERSION'),
        'timestamp': app.config.get('APP_VERSION') if app.config.get('APP_VERSION') and len(app.config.get('APP_VERSION')) == 14 else None
    }
    
    if version_info['timestamp']:
        # Parse timestamp format YYYYMMDDHHMMSS
        ts = version_info['timestamp']
        try:
            version_info['build_date'] = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:14]} UTC"
        except:
            version_info['build_date'] = ts
    
    return jsonify(version_info)

@app.errorhandler(413)
def too_large(e):
    """Handle file too large error"""
    max_size_mb = app.config.get('MAX_CONTENT_LENGTH', 10485760) // (1024 * 1024)
    flash(f"File too large. Maximum size is {max_size_mb}MB", "error")
    return redirect(url_for('index'))

@app.errorhandler(500)
def server_error(e):
    """Handle server errors"""
    logger.error(f"Server error: {e}")
    flash("An internal server error occurred", "error")
    return redirect(url_for('index'))

if __name__ == '__main__':
    try:
        host = config['server']['host']
        port = config['server']['port']
        debug = config['server']['debug']
        
        logger.info(f"Starting Photo Uploader server on {host}:{port}")
        logger.info(f"Upload folder: {app.config['UPLOAD_FOLDER']}")
        logger.info(f"Debug mode: {debug}")
        logger.info(f"Config file: config/config.json")
        
        if debug:
            # Local development only: the Flask/Werkzeug reloader.
            app.run(host=host, port=port, debug=True)
        else:
            from waitress import serve
            serve(app, host=host, port=port, threads=8, ident='photo-uploader')
    except Exception as e:
        logger.error(f"Failed to start server: {e}")
        sys.exit(1)