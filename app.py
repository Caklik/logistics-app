from flask import Flask, render_template_string, request, redirect, url_for, jsonify, flash, session
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, timedelta
import uuid
from werkzeug.security import generate_password_hash, check_password_hash
import requests
import json
import threading
import time
import math
import re

app = Flask(__name__)
app.config['SECRET_KEY'] = 'zip-delivery-services-key-2026'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///carrier_loads.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    "connect_args": {"check_same_thread": False}
}

db = SQLAlchemy(app)

# ==============================================================================
# 1. DATABASE MODELS
# ==============================================================================

class CarrierUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    company_name = db.Column(db.String(150), default="ZIP DELIVERY SERVICES LLC")

class Load(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tracking_uuid = db.Column(db.String(64), unique=True, nullable=False, default=lambda: uuid.uuid4().hex)
    broker_company = db.Column(db.String(150), nullable=False)
    broker_load_ref = db.Column(db.String(50), nullable=False)
    origin = db.Column(db.String(200), nullable=False)
    destination = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(50), default='Dispatched')
    
    pickup_date = db.Column(db.String(50), nullable=True)
    delivery_date = db.Column(db.String(50), nullable=True)
    
    driver_name = db.Column(db.String(100))
    driver_phone = db.Column(db.String(30))
    truck_number = db.Column(db.String(50))
    trailer_number = db.Column(db.String(50))
    
    current_lat = db.Column(db.Float, default=39.8283)
    current_lng = db.Column(db.Float, default=-98.5795)
    last_location_name = db.Column(db.String(200), default="Waiting for Route Start")
    
    # Сохраняем координаты origin и destination для возможности пересчёта маршрута
    origin_lat = db.Column(db.Float)
    origin_lng = db.Column(db.Float)
    dest_lat = db.Column(db.Float)
    dest_lng = db.Column(db.Float)
    
    route_coords = db.Column(db.Text, nullable=True)
    is_simulating = db.Column(db.Boolean, default=False)
    
    # NEW: Store Landstar tracking link
    landstar_tracking_url = db.Column(db.String(600), nullable=True)
    
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'tracking_uuid': self.tracking_uuid,
            'broker_company': self.broker_company,
            'broker_load_ref': self.broker_load_ref,
            'origin': self.origin,
            'destination': self.destination,
            'status': self.status,
            'pickup_date': self.pickup_date,
            'delivery_date': self.delivery_date,
            'driver_name': self.driver_name,
            'driver_phone': self.driver_phone,
            'truck_number': self.truck_number,
            'trailer_number': self.trailer_number,
            'current_lat': self.current_lat,
            'current_lng': self.current_lng,
            'last_location_name': self.last_location_name,
            'route_coords': json.loads(self.route_coords) if self.route_coords else [],
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S UTC')
        }

def create_initial_data():
    db.create_all()
    if not CarrierUser.query.filter_by(username='admin').first():
        admin = CarrierUser(username='admin', 
                          password_hash=generate_password_hash('admin123'),
                          company_name='ZIP DELIVERY SERVICES LLC')
        db.session.add(admin)
        db.session.commit()

# ==============================================================================
# 2. LANDSTAR PARSING + GEOGRAPHIC SERVICES
# ==============================================================================

def parse_landstar_position(landstar_url):
    """
    Tries to extract current coordinates from a Landstar Clarity tracking link.
    Returns (lat, lng, location_name) or (None, None, None)
    """
    if not landstar_url:
        return None, None, None

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    }

    try:
        response = requests.get(landstar_url, headers=headers, timeout=12)
        html = response.text

        # Common patterns for latitude/longitude in tracking pages
        lat_patterns = [
            r'"lat(?:itude)?"\s*:\s*["\']?([\d.-]+)',
            r'"latitude"\s*:\s*["\']?([\d.-]+)',
            r'lat["\']?\s*[:=]\s*["\']?([\d.-]+)',
            r'"currentLat"\s*:\s*["\']?([\d.-]+)',
        ]
        lng_patterns = [
            r'"lon(?:gitude)?"\s*:\s*["\']?([\d.-]+)',
            r'"longitude"\s*:\s*["\']?([\d.-]+)',
            r'lon["\']?\s*[:=]\s*["\']?([\d.-]+)',
            r'"currentLon"\s*:\s*["\']?([\d.-]+)',
        ]

        lat = None
        lng = None

        for pattern in lat_patterns:
            match = re.search(pattern, html, re.IGNORECASE)
            if match:
                lat = float(match.group(1))
                break

        for pattern in lng_patterns:
            match = re.search(pattern, html, re.IGNORECASE)
            if match:
                lng = float(match.group(1))
                break

        if lat and lng:
            location_match = re.search(r'"location"?\s*:\s*["\']([^"\']{5,70})["\']', html, re.IGNORECASE)
            location_name = location_match.group(1).strip() if location_match else None
            return lat, lng, location_name

    except Exception as e:
        print(f"Landstar parsing error: {e}")

    return None, None, None


def geocode_address(address):
    url = f"https://nominatim.openstreetmap.org/search?q={address}&format=json&limit=1"
    headers = {'User-Agent': 'ZipDeliveryServicesLogisticsPortal/2.0 (contact@zipdelivery.llc)'}
    try:
        response = requests.get(url, headers=headers, timeout=5)
        if response.status_code == 200 and len(response.json()) > 0:
            data = response.json()[0]
            return float(data['lat']), float(data['lon'])
    except Exception as e:
        print(f"Geocoding error: {e}")
    return None, None


def get_real_road_route(lat1, lon1, lat2, lon2):
    url = f"http://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=full&geometries=geojson"
    try:
        response = requests.get(url, timeout=5)
        if response.status_code == 200:
            data = response.json()
            if data['code'] == 'Ok':
                return data['routes'][0]['geometry']['coordinates']
    except Exception as e:
        print(f"OSRM route error: {e}")
    return [[lon1, lat1], [lon2, lat2]]


def haversine_distance(lat1, lon1, lat2, lon2):
    R = 3958.8
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    return R * c


def reverse_geocode_location(lat, lng):
    """
    Reverse geocode coordinates to a human-readable city/state string.
    Used to show meaningful Current Location (city) in broker tracking view.
    """
    if lat is None or lng is None:
        return None
    url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lng}&zoom=10&addressdetails=1"
    headers = {'User-Agent': 'ZipDeliveryServicesLogisticsPortal/2.0 (contact@zipdelivery.llc)'}
    try:
        response = requests.get(url, headers=headers, timeout=6)
        if response.status_code == 200:
            data = response.json()
            address = data.get('address', {})
            city = address.get('city') or address.get('town') or address.get('village') or address.get('hamlet') or address.get('suburb')
            state = address.get('state') or address.get('county')
            if city and state:
                return f"{city}, {state}"
            elif city:
                return city
            elif state:
                return state
            else:
                display = data.get('display_name', '')
                if display:
                    return display.split(',')[0].strip()
    except Exception as e:
        print(f"Reverse geocode error: {e}")
    return None


# ==============================================================================
# 3. TRUCK SIMULATION
# ==============================================================================

def run_truck_simulation(app_context, load_id, speed_mph):
    with app_context:
        load = Load.query.get(load_id)
        if not load or not load.route_coords:
            return
        
        load.is_simulating = True
        load.status = 'In Transit'
        # Set meaningful location name with city at simulation start (only 1 API call)
        init_city = reverse_geocode_location(load.current_lat, load.current_lng)
        if init_city:
            load.last_location_name = f"En route from {init_city}"
        else:
            load.last_location_name = "In Transit"
        db.session.commit()
        
        coords = json.loads(load.route_coords)
        tick_interval = 4
        miles_per_tick = (speed_mph / 3600.0) * tick_interval
        current_index = 0
        
        while current_index < len(coords) - 1:
            db.session.refresh(load)
            if not load.is_simulating or load.status in ('Done', 'Arrived'):
                break
                
            start_lon, start_lat = coords[current_index]
            end_lon, end_lat = coords[current_index + 1]
            segment_distance = haversine_distance(start_lat, start_lon, end_lat, end_lon)
            
            if segment_distance <= miles_per_tick:
                load.current_lat = end_lat
                load.current_lng = end_lon
                current_index += 1
            else:
                ratio = miles_per_tick / segment_distance
                load.current_lat = start_lat + (end_lat - start_lat) * ratio
                load.current_lng = start_lon + (end_lon - start_lon) * ratio
                coords[current_index] = [load.current_lng, load.current_lat]
            
            # Do NOT overwrite last_location_name every tick to avoid rate limits and keep city name stable
            db.session.commit()
            time.sleep(tick_interval)
        
        db.session.refresh(load)
        if load.is_simulating:
            load.is_simulating = False
            load.status = 'Arrived'  # Changed to Arrived so it stays in active until manually marked Done
            # Set final location with destination city (only 1 API call)
            final_city = reverse_geocode_location(load.current_lat, load.current_lng)
            if final_city:
                load.last_location_name = f"Arrived at {final_city}"
            else:
                load.last_location_name = "Arrived at Destination"
            if not load.delivery_date:
                load.delivery_date = datetime.now().strftime('%Y-%m-%d')
            db.session.commit()

# ==============================================================================
# 4. ROUTES
# ==============================================================================

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = CarrierUser.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            session['user_id'] = user.id
            return redirect(url_for('dashboard'))
        flash("Invalid administrator credentials. Please try again.", "danger")
    return render_template_string(LOGIN_HTML)

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    return redirect(url_for('login'))

@app.route('/dashboard')
def dashboard():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = CarrierUser.query.get(session['user_id'])
    active_loads = Load.query.filter(Load.status != 'Done').order_by(Load.created_at.desc()).all()
    completed_loads = Load.query.filter_by(status='Done').order_by(Load.created_at.desc()).all()
    return render_template_string(DASHBOARD_HTML, 
                                  active_loads=active_loads, 
                                  completed_loads=completed_loads, 
                                  company=user.company_name)

@app.route('/dashboard/add_load', methods=['POST'])
def add_load():
    if 'user_id' not in session:
        return redirect(url_for('login'))
        
    origin = request.form.get('origin')
    destination = request.form.get('destination')
    
    origin_lat = request.form.get('origin_lat')
    origin_lng = request.form.get('origin_lng')
    dest_lat = request.form.get('dest_lat')
    dest_lng = request.form.get('dest_lng')
    
    if origin_lat and origin_lng:
        orig_lat, orig_lng = float(origin_lat), float(origin_lng)
    else:
        orig_lat, orig_lng = geocode_address(origin)
    
    if dest_lat and dest_lng:
        destination_lat, destination_lng = float(dest_lat), float(dest_lng)
    else:
        destination_lat, destination_lng = geocode_address(destination)
    
    if not orig_lat: orig_lat, orig_lng = 40.7128, -74.0060
    if not destination_lat: destination_lat, destination_lng = 34.0522, -118.2437
    
    route_points = get_real_road_route(orig_lat, orig_lng, destination_lat, destination_lng)
    
    new_load = Load(
        broker_company=request.form.get('broker_company'),
        broker_load_ref=request.form.get('broker_load_ref'),
        origin=origin,
        destination=destination,
        driver_name=request.form.get('driver_name'),
        driver_phone=request.form.get('driver_phone'),
        truck_number=request.form.get('truck_number'),
        trailer_number=request.form.get('trailer_number'),
        pickup_date=request.form.get('pickup_date') or None,
        delivery_date=request.form.get('delivery_date') or None,
        landstar_tracking_url=request.form.get('landstar_tracking_url') or None,
        current_lat=orig_lat,
        current_lng=orig_lng,
        origin_lat=orig_lat,
        origin_lng=orig_lng,
        dest_lat=destination_lat,
        dest_lng=destination_lng,
        route_coords=json.dumps(route_points),
        status='Dispatched'
    )
    db.session.add(new_load)
    db.session.commit()
    return redirect(url_for('dashboard'))

@app.route('/dashboard/add_old_load', methods=['POST'])
def add_old_load():
    if 'user_id' not in session:
        return redirect(url_for('login'))
        
    pickup_date_str = request.form.get('pickup_date')
    delivery_date_str = request.form.get('delivery_date')
    
    old_load = Load(
        broker_company=request.form.get('broker_company'),
        broker_load_ref=request.form.get('broker_load_ref'),
        origin=request.form.get('origin'),
        destination=request.form.get('destination'),
        driver_name=request.form.get('driver_name'),
        driver_phone=request.form.get('driver_phone'),
        pickup_date=pickup_date_str,
        delivery_date=delivery_date_str,
        landstar_tracking_url=request.form.get('landstar_tracking_url') or None,
        status='Done',
        last_location_name="Archived Historical Data"
    )
    
    try:
        if delivery_date_str:
            base_date = datetime.strptime(delivery_date_str, '%Y-%m-%d')
            old_load.created_at = base_date - timedelta(days=5)
            old_load.updated_at = base_date
        elif pickup_date_str:
            base_date = datetime.strptime(pickup_date_str, '%Y-%m-%d')
            old_load.created_at = base_date
            old_load.updated_at = base_date + timedelta(days=2)
    except (ValueError, TypeError):
        pass
    
    db.session.add(old_load)
    db.session.commit()
    return redirect(url_for('dashboard'))

@app.route('/dashboard/update_status/<int:load_id>', methods=['POST'])
def update_status(load_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    load = Load.query.get_or_404(load_id)
    new_status = request.form.get('status')
    load.status = new_status
    
    if new_status == 'Done':
        load.is_simulating = False
        if not load.delivery_date:
            load.delivery_date = datetime.now().strftime('%Y-%m-%d')
        load.last_location_name = "Delivered at Destination"
    elif new_status == 'Arrived':
        load.is_simulating = False
        if not load.delivery_date:
            load.delivery_date = datetime.now().strftime('%Y-%m-%d')
        # Keep existing location name (which should have city from sim end) or set generic
        if not load.last_location_name or load.last_location_name == "In Transit":
            load.last_location_name = "Arrived at Destination"
    elif new_status == 'Departed':
        load.is_simulating = False
        load.last_location_name = load.last_location_name or "Departed from Origin"
    elif new_status == 'In Transit':
        load.last_location_name = load.last_location_name or "In Transit"
    elif new_status == 'Dispatched':
        load.last_location_name = "Dispatched - Awaiting departure"
    
    db.session.commit()
    return redirect(url_for('dashboard'))

@app.route('/dashboard/update_position/<int:load_id>', methods=['POST'])
def update_position(load_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    load = Load.query.get_or_404(load_id)
    
    try:
        new_lat = float(request.form.get('lat'))
        new_lng = float(request.form.get('lng'))
        raw_location_name = request.form.get('location_name', '').strip()
        
        # If user didn't provide a custom name (or used placeholder), auto-detect city for better UX in broker view
        if not raw_location_name or raw_location_name.lower() in ['manual position update', 'manual update', '']:
            auto_city = reverse_geocode_location(new_lat, new_lng)
            location_name = auto_city if auto_city else "Updated position on map"
        else:
            location_name = raw_location_name
        
        load.current_lat = new_lat
        load.current_lng = new_lng
        load.last_location_name = location_name
        
        if load.is_simulating:
            load.is_simulating = False

        # Rebuild exact real-road route from the NEW position (set by admin on map) to destination
        # This ensures that when admin clicks "Start Tracking" later, it uses precise route from adjusted point
        if load.dest_lat and load.dest_lng:
            new_route = get_real_road_route(new_lat, new_lng, load.dest_lat, load.dest_lng)
            load.route_coords = json.dumps(new_route)
            flash("Position updated and route rebuilt from new location to destination. Ready for Start Tracking.", "success")
        else:
            flash("Position updated.", "success")
            
        db.session.commit()
        return redirect(url_for('dashboard'))
    except (ValueError, TypeError):
        flash("Invalid coordinates provided.", "danger")
        return redirect(url_for('dashboard'))

# NEW: Sync position from Landstar
@app.route('/dashboard/sync_landstar/<int:load_id>', methods=['POST'])
def sync_landstar(load_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    load = Load.query.get_or_404(load_id)
    
    if not load.landstar_tracking_url:
        flash("No Landstar tracking link saved for this load.", "warning")
        return redirect(url_for('dashboard'))
    
    lat, lng, location_name = parse_landstar_position(load.landstar_tracking_url)
    
    if lat and lng:
        load.current_lat = lat
        load.current_lng = lng
        # Use parsed location_name if available from Landstar HTML, else reverse geocode to show real city
        if not location_name:
            location_name = reverse_geocode_location(lat, lng)
        load.last_location_name = location_name or "Updated from external tracking"
        
        if load.is_simulating:
            load.is_simulating = False
        
        if load.status == 'Dispatched':
            load.status = 'In Transit'
            
        db.session.commit()
        flash("Position successfully synced from Landstar link.", "success")
    else:
        flash("Could not extract live coordinates from the Landstar link. Try updating position manually on the map.", "danger")
    
    return redirect(url_for('dashboard'))

@app.route('/dashboard/start_simulation/<int:load_id>', methods=['POST'])
def start_simulation(load_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    load = Load.query.get_or_404(load_id)
    speed = int(request.form.get('speed', 65))
    
    try:
        if not load.is_simulating and load.status not in ('Done', 'Arrived'):
            # Set flags immediately → dashboard instantly shows "Moving"
            load.is_simulating = True
            load.status = 'In Transit'
            
            # Rebuild real road route from CURRENT position (your main request)
            if (getattr(load, 'dest_lat', None) is not None and
                getattr(load, 'dest_lng', None) is not None and
                getattr(load, 'current_lat', None) is not None and
                getattr(load, 'current_lng', None) is not None):
                try:
                    new_route = get_real_road_route(load.current_lat, load.current_lng, load.dest_lat, load.dest_lng)
                    if new_route and len(new_route) > 0:
                        load.current_lng = new_route[0][0]
                        load.current_lat = new_route[0][1]
                        load.route_coords = json.dumps(new_route)
                        # last_location_name already set nicely by position update or previous; thread will set "En route from CITY"
                except Exception as e:
                    print(f"[Start Tracking] Route rebuild error: {e}")
            
            # Fallback if no route_coords
            if not getattr(load, 'route_coords', None):
                try:
                    clat = getattr(load, 'current_lat', 39.8283) or 39.8283
                    clng = getattr(load, 'current_lng', -98.5795) or -98.5795
                    dlat = getattr(load, 'dest_lat', None)
                    dlng = getattr(load, 'dest_lng', None)
                    if dlat is not None and dlng is not None:
                        load.route_coords = json.dumps([[clng, clat], [dlng, dlat]])
                except:
                    pass
            
            db.session.commit()
            
            # Correct Flask way to create context for background thread
            ctx = app.app_context()
            t = threading.Thread(target=run_truck_simulation, args=(ctx, load.id, speed))
            t.daemon = True
            t.start()
            
            flash("Start Tracking activated! Truck is now moving along the real route.", "success")
        else:
            flash("Cannot start tracking (already moving or done).", "warning")
    except Exception as e:
        print(f"[ERROR in start_simulation]: {e}")
        import traceback
        traceback.print_exc()
        flash(f"Error starting tracking: {str(e)}", "danger")
    
    return redirect(url_for('dashboard'))

@app.route('/dashboard/stop_simulation/<int:load_id>', methods=['POST'])
def stop_simulation(load_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    load = Load.query.get_or_404(load_id)
    load.is_simulating = False
    db.session.commit()
    return redirect(url_for('dashboard'))

@app.route('/track/<uuid>')
def broker_track(uuid):
    load = Load.query.filter_by(tracking_uuid=uuid).first_or_404()
    carrier = CarrierUser.query.first()
    return render_template_string(BROKER_TRACK_HTML, load=load.to_dict(), carrier_name=carrier.company_name)

@app.route('/api/track/<uuid>')
def api_track(uuid):
    load = Load.query.filter_by(tracking_uuid=uuid).first_or_404()
    return jsonify(load.to_dict())

# ==============================================================================
# 5. HTML TEMPLATES
# ==============================================================================

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>ZIP DELIVERY SERVICES LLC - Admin Login</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #1a1e29; color: #fff; height: 100vh; display: flex; align-items: center; justify-content: center; }
        .card { background: #242b3d; border: none; border-radius: 12px; width: 400px; box-shadow: 0 8px 24px rgba(0,0,0,0.3); }
        .btn-primary { background: #3867d6; border: none; }
        .btn-primary:hover { background: #2b52b3; }
    </style>
</head>
<body>
    <div class="card p-4">
        <h3 class="text-center mb-4 fw-bold text-info">ZIP DELIVERY SERVICES LLC</h3>
        <p class="text-center text-muted small">Professional Logistics Dispatch &amp; Broker Tracking Portal</p>
        {% with messages = get_flashed_messages() %}
          {% if messages %}
            {% for msg in messages %}<div class="alert alert-danger py-2 small text-center">{{ msg }}</div>{% endfor %}
          {% endif %}
        {% endwith %}
        <form method="POST">
            <div class="mb-3">
                <label class="form-label text-light small">Username</label>
                <input type="text" name="username" class="form-control bg-dark text-white border-secondary" required placeholder="admin">
            </div>
            <div class="mb-4">
                <label class="form-label text-light small">Password</label>
                <input type="password" name="password" class="form-control bg-dark text-white border-secondary" required placeholder="••••••••">
            </div>
            <button type="submit" class="btn btn-primary w-100 py-2 fw-bold">Sign In to Dispatch Portal</button>
        </form>
    </div>
</body>
</html>
"""

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Dispatch Center - {{ company }}</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
    <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
    <style>
        body { background-color: #f4f6f9; font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; }
        .navbar { background-color: #1e272e !important; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }
        .metric-box { border-radius: 8px; color: white; padding: 20px; box-shadow: 0 4px 15px rgba(0,0,0,0.05); }
        .bg-active-box { background: linear-gradient(135deg, #3867d6, #4b7bec); }
        .bg-done-box { background: linear-gradient(135deg, #20bf6b, #26de81); }
        
        .autocomplete-suggestions {
            position: absolute; background: white; border: 1px solid #ced4da; border-radius: 8px;
            max-height: 240px; overflow-y: auto; z-index: 1050; box-shadow: 0 6px 16px rgba(0,0,0,0.12); width: 100%;
        }
        .autocomplete-suggestion { padding: 11px 16px; cursor: pointer; font-size: 0.92rem; border-bottom: 1px solid #f1f3f5; }
        .autocomplete-suggestion:hover { background-color: #f8f9fa; }
        .position-relative { position: relative; }
        
        #positionMap { height: 420px; width: 100%; border-radius: 8px; }
        .modal-xl { max-width: 1100px; }
    </style>
</head>
<body>
    <nav class="navbar navbar-dark bg-dark mb-4">
        <div class="container-fluid px-4">
            <a class="navbar-brand fw-bold text-info" href="#">🚚 {{ company }} Dispatch Center</a>
            <a href="{{ url_for('logout') }}" class="btn btn-outline-danger btn-sm px-3">Logout</a>
        </div>
    </nav>

    <div class="container-fluid px-4">
        <div class="row mb-4">
            <div class="col-md-6 mb-3 mb-md-0">
                <div class="metric-box bg-active-box d-flex justify-content-between align-items-center">
                    <div>
                        <h4 class="mb-1">Active Loads</h4>
                        <p class="mb-0 opacity-75">Currently in transit or ready to dispatch</p>
                    </div>
                    <h1 class="display-4 mb-0 fw-bold">{{ active_loads|length }}</h1>
                </div>
            </div>
            <div class="col-md-6">
                <div class="metric-box bg-done-box d-flex justify-content-between align-items-center">
                    <div>
                        <h4 class="mb-1">Completed Loads</h4>
                        <p class="mb-0 opacity-75">Historical successfully delivered shipments</p>
                    </div>
                    <h1 class="display-4 mb-0 fw-bold">{{ completed_loads|length }}</h1>
                </div>
            </div>
        </div>

        <div class="row">
            <!-- Forms -->
            <div class="col-xl-4 mb-4">
                <!-- New Load -->
                <div class="card shadow-sm mb-4 border-0">
                    <div class="card-header bg-primary text-white py-3">🆕 Dispatch New Load</div>
                    <div class="card-body p-4">
                        <form action="{{ url_for('add_load') }}" method="POST">
                            <div class="mb-2">
                                <input type="text" name="broker_company" class="form-control" placeholder="Broker Company" required>
                            </div>
                            <div class="mb-2">
                                <input type="text" name="broker_load_ref" class="form-control" placeholder="Load Reference #" required>
                            </div>
                            
                            <div class="mb-2 position-relative">
                                <input type="text" id="origin-input" name="origin" class="form-control" placeholder="Origin (start typing...)" required>
                                <input type="hidden" id="origin-lat" name="origin_lat">
                                <input type="hidden" id="origin-lng" name="origin_lng">
                                <div id="origin-suggestions" class="autocomplete-suggestions" style="display:none;"></div>
                            </div>
                            
                            <div class="mb-2 position-relative">
                                <input type="text" id="destination-input" name="destination" class="form-control" placeholder="Destination (start typing...)" required>
                                <input type="hidden" id="dest-lat" name="dest_lat">
                                <input type="hidden" id="dest-lng" name="dest_lng">
                                <div id="destination-suggestions" class="autocomplete-suggestions" style="display:none;"></div>
                            </div>
                            
                            <div class="row g-2 mb-2">
                                <div class="col"><input type="text" name="driver_name" class="form-control" placeholder="Driver Name"></div>
                                <div class="col"><input type="text" name="driver_phone" class="form-control" placeholder="Driver Phone"></div>
                            </div>
                            <div class="row g-2 mb-2">
                                <div class="col"><input type="text" name="truck_number" class="form-control" placeholder="Truck #"></div>
                                <div class="col"><input type="text" name="trailer_number" class="form-control" placeholder="Trailer #"></div>
                            </div>
                            
                            <div class="row g-2 mb-3">
                                <div class="col">
                                    <label class="form-label small text-muted mb-1">Pickup Date</label>
                                    <input type="date" name="pickup_date" class="form-control">
                                </div>
                                <div class="col">
                                    <label class="form-label small text-muted mb-1">Expected Delivery</label>
                                    <input type="date" name="delivery_date" class="form-control">
                                </div>
                            </div>

                            <!-- Landstar Field -->
                            <div class="mb-3">
                                <label class="form-label small text-muted mb-1">Landstar Tracking Link (optional)</label>
                                <input type="url" name="landstar_tracking_url" class="form-control" placeholder="https://clarity.landstaronline.com/customer?token=...">
                                <div class="form-text small">We can sync live coordinates from this link.</div>
                            </div>
                            
                            <button type="submit" class="btn btn-primary w-100 py-2 fw-semibold">Generate Real Route &amp; Create Load</button>
                        </form>
                    </div>
                </div>

                <!-- Historical -->
                <div class="card shadow-sm border-0">
                    <div class="card-header bg-secondary text-white py-3">📜 Add Historical Load (Backdated)</div>
                    <div class="card-body p-4">
                        <form action="{{ url_for('add_old_load') }}" method="POST">
                            <div class="mb-2"><input type="text" name="broker_company" class="form-control" placeholder="Broker Company" required></div>
                            <div class="mb-2"><input type="text" name="broker_load_ref" class="form-control" placeholder="Load Reference #" required></div>
                            <div class="row g-2 mb-2">
                                <div class="col"><input type="text" name="origin" class="form-control" placeholder="Origin" required></div>
                                <div class="col"><input type="text" name="destination" class="form-control" placeholder="Destination" required></div>
                            </div>
                            <div class="row g-2 mb-2">
                                <div class="col"><input type="text" name="driver_name" class="form-control" placeholder="Driver Name"></div>
                                <div class="col"><input type="text" name="driver_phone" class="form-control" placeholder="Driver Phone"></div>
                            </div>
                            <div class="row g-2 mb-3">
                                <div class="col">
                                    <label class="form-label small text-muted mb-1">Pickup Date</label>
                                    <input type="date" name="pickup_date" class="form-control" required>
                                </div>
                                <div class="col">
                                    <label class="form-label small text-muted mb-1">Delivery Date</label>
                                    <input type="date" name="delivery_date" class="form-control" required>
                                </div>
                            </div>

                            <div class="mb-3">
                                <label class="form-label small text-muted mb-1">Landstar Tracking Link (optional)</label>
                                <input type="url" name="landstar_tracking_url" class="form-control" placeholder="https://clarity.landstaronline.com/customer?token=...">
                            </div>

                            <div class="alert alert-light small py-2 mb-3">This load will be backdated so it looks historical to brokers.</div>
                            <button type="submit" class="btn btn-secondary w-100">Archive as Completed (Done)</button>
                        </form>
                    </div>
                </div>
            </div>

            <!-- Active Loads -->
            <div class="col-xl-8">
                <div class="card shadow-sm mb-4 border-0">
                    <div class="card-header bg-dark text-white py-3">📍 Current Active Shipments</div>
                    <div class="card-body p-0">
                        <div class="table-responsive">
                            <table class="table table-hover align-middle mb-0">
                                <thead class="table-light">
                                    <tr>
                                        <th>Broker / Ref</th>
                                        <th>Route</th>
                                        <th>Status</th>
                                        <th>Controls</th>
                                        <th>Tracking &amp; Position</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {% for load in active_loads %}
                                    <tr>
                                        <td class="px-3">
                                            <span class="fw-bold text-dark">{{ load.broker_load_ref }}</span><br>
                                            <small class="text-muted">{{ load.broker_company }}</small>
                                        </td>
                                        <td>
                                            <div class="small"><strong>From:</strong> {{ load.origin }}</div>
                                            <div class="small"><strong>To:</strong> {{ load.destination }}</div>
                                        </td>
                                        <td>
                                            {% if load.is_simulating %}
                                                <span class="badge bg-success p-2">Moving</span>
                                            {% elif load.status == 'Arrived' %}
                                                <span class="badge bg-info p-2">Arrived</span>
                                            {% elif load.status == 'Departed' %}
                                                <span class="badge bg-primary p-2">Departed</span>
                                            {% elif load.status == 'In Transit' %}
                                                <span class="badge bg-warning text-dark p-2">In Transit</span>
                                            {% else %}
                                                <span class="badge bg-warning text-dark p-2">{{ load.status }}</span>
                                            {% endif %}
                                            <div class="text-muted small mt-1" style="font-size:0.75rem;">{{ load.last_location_name }}</div>
                                        </td>
                                        <td style="min-width: 210px;">
                                            <!-- Status -->
                                            <form action="{{ url_for('update_status', load_id=load.id) }}" method="POST" class="d-flex gap-1 mb-2">
                                                <select name="status" class="form-select form-select-sm" style="width: 115px;">
                                                    <option value="Dispatched" {% if load.status == 'Dispatched' %}selected{% endif %}>Dispatched</option>
                                                    <option value="Departed" {% if load.status == 'Departed' %}selected{% endif %}>Departed</option>
                                                    <option value="In Transit" {% if load.status == 'In Transit' %}selected{% endif %}>In Transit</option>
                                                    <option value="Arrived" {% if load.status == 'Arrived' %}selected{% endif %}>Arrived</option>
                                                    <option value="Done">Done</option>
                                                </select>
                                                <button type="submit" class="btn btn-outline-primary btn-sm">Update</button>
                                            </form>
                                            
                                            <!-- Simulation -->
                                            {% if load.is_simulating %}
                                                <form action="{{ url_for('stop_simulation', load_id=load.id) }}" method="POST">
                                                    <button type="submit" class="btn btn-danger btn-sm w-100 mb-1">Stop Tracking</button>
                                                </form>
                                            {% else %}
                                                <form action="{{ url_for('start_simulation', load_id=load.id) }}" method="POST" class="d-flex gap-1 mb-1">
                                                    <input type="number" name="speed" value="65" class="form-control form-control-sm" style="width: 60px;" min="10" max="150">
                                                    <button type="submit" class="btn btn-success btn-sm flex-grow-1">Start Tracking</button>
                                                </form>
                                            {% endif %}

                                            <!-- Landstar Sync -->
                                            {% if load.landstar_tracking_url %}
                                            <form action="{{ url_for('sync_landstar', load_id=load.id) }}" method="POST">
                                                <button type="submit" class="btn btn-info btn-sm w-100">Sync from Landstar</button>
                                            </form>
                                            {% endif %}
                                        </td>
                                        <td>
                                            <div class="d-flex flex-column gap-1">
                                                <a href="{{ url_for('broker_track', uuid=load.tracking_uuid) }}" target="_blank" class="btn btn-outline-info btn-sm">View Live Map</a>
                                                <button type="button" class="btn btn-outline-secondary btn-sm" onclick="copyTrackingLink('{{ load.tracking_uuid }}')">Copy Tracking Link</button>
                                                <button type="button" class="btn btn-warning btn-sm" 
                                                        onclick="openPositionModal({{ load.id }}, '{{ load.tracking_uuid }}', {{ load.current_lat }}, {{ load.current_lng }}, '{{ load.last_location_name|replace("'", "\\'") }}')">
                                                    Adjust Position on Map
                                                </button>
                                            </div>
                                        </td>
                                    </tr>
                                    {% else %}
                                    <tr><td colspan="5" class="text-center py-4 text-muted">No active shipments.</td></tr>
                                    {% endfor %}
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>

                <!-- Completed -->
                <div class="card shadow-sm border-0">
                    <div class="card-header bg-success text-white py-3">✅ Completed Loads (History)</div>
                    <div class="card-body p-0">
                        <div class="table-responsive">
                            <table class="table table-striped mb-0 text-muted">
                                <thead class="table-light">
                                    <tr>
                                        <th>Ref / Broker</th>
                                        <th>Route</th>
                                        <th>Pickup</th>
                                        <th>Delivery</th>
                                        <th>Status</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {% for load in completed_loads %}
                                    <tr>
                                        <td class="px-3 fw-bold">{{ load.broker_load_ref }}<br><small>{{ load.broker_company }}</small></td>
                                        <td>{{ load.origin }} → {{ load.destination }}</td>
                                        <td>{{ load.pickup_date or 'N/A' }}</td>
                                        <td>{{ load.delivery_date or 'N/A' }}</td>
                                        <td><span class="badge bg-secondary px-2 py-1">Done</span></td>
                                    </tr>
                                    {% else %}
                                    <tr><td colspan="5" class="text-center py-4">History is empty.</td></tr>
                                    {% endfor %}
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Position Modal -->
    <div class="modal fade" id="positionModal" tabindex="-1" aria-hidden="true">
        <div class="modal-dialog modal-xl">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">Adjust Truck Position - <span id="modalLoadRef"></span></h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <div class="row">
                        <div class="col-md-8">
                            <div id="positionMap"></div>
                            <div class="form-text mt-2">Click on the map or drag the marker.</div>
                        </div>
                        <div class="col-md-4">
                            <form id="positionForm" method="POST">
                                <input type="hidden" id="modalLoadId" name="load_id">
                                <div class="mb-3">
                                    <label class="form-label">New Latitude</label>
                                    <input type="text" class="form-control" id="modalLat" name="lat" readonly>
                                </div>
                                <div class="mb-3">
                                    <label class="form-label">New Longitude</label>
                                    <input type="text" class="form-control" id="modalLng" name="lng" readonly>
                                </div>
                                <div class="mb-3">
                                    <label class="form-label">Location Name</label>
                                    <input type="text" class="form-control" id="modalLocationName" name="location_name">
                                </div>
                                <div class="d-grid gap-2">
                                    <button type="submit" class="btn btn-warning">Save New Position</button>
                                    <button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Cancel</button>
                                </div>
                            </form>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Toast -->
    <div class="position-fixed bottom-0 end-0 p-3" style="z-index: 1100">
        <div id="copyToast" class="toast align-items-center text-white bg-success border-0" role="alert">
            <div class="d-flex">
                <div class="toast-body fw-medium">Tracking link copied to clipboard!</div>
                <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        function setupAutocomplete(inputId, suggestionsId, latId, lngId) {
            const input = document.getElementById(inputId);
            const suggestionsBox = document.getElementById(suggestionsId);
            const latField = document.getElementById(latId);
            const lngField = document.getElementById(lngId);
            let debounceTimer;
            
            input.addEventListener('input', function() {
                clearTimeout(debounceTimer);
                const query = this.value.trim();
                if (query.length < 3) { suggestionsBox.style.display = 'none'; return; }
                
                debounceTimer = setTimeout(() => {
                    fetch(`https://nominatim.openstreetmap.org/search?q=${encodeURIComponent(query)}&format=json&limit=6`)
                        .then(r => r.json())
                        .then(data => {
                            suggestionsBox.innerHTML = '';
                            if (!data.length) { suggestionsBox.style.display = 'none'; return; }
                            data.forEach(place => {
                                const div = document.createElement('div');
                                div.className = 'autocomplete-suggestion';
                                div.innerHTML = `<strong>${place.display_name.split(',')[0]}</strong><small class="text-muted d-block">${place.display_name}</small>`;
                                div.onclick = () => {
                                    input.value = place.display_name;
                                    if (latField) latField.value = place.lat;
                                    if (lngField) lngField.value = place.lon;
                                    suggestionsBox.style.display = 'none';
                                };
                                suggestionsBox.appendChild(div);
                            });
                            suggestionsBox.style.display = 'block';
                        });
                }, 320);
            });
            
            document.addEventListener('click', e => {
                if (!input.contains(e.target) && !suggestionsBox.contains(e.target)) suggestionsBox.style.display = 'none';
            });
        }
        
        document.addEventListener('DOMContentLoaded', () => {
            setupAutocomplete('origin-input', 'origin-suggestions', 'origin-lat', 'origin-lng');
            setupAutocomplete('destination-input', 'destination-suggestions', 'dest-lat', 'dest-lng');
        });
        
        function copyTrackingLink(uuid) {
            const link = window.location.origin + '/track/' + uuid;
            navigator.clipboard.writeText(link).then(() => {
                const toast = new bootstrap.Toast(document.getElementById('copyToast'), { delay: 2200 });
                toast.show();
            }).catch(() => prompt('Copy this link:', link));
        }
        
        let positionMap = null;
        let positionMarker = null;
        
        function openPositionModal(loadId, trackingUuid, currentLat, currentLng, currentLocation) {
            document.getElementById('modalLoadId').value = loadId;
            document.getElementById('modalLat').value = currentLat;
            document.getElementById('modalLng').value = currentLng;
            document.getElementById('modalLocationName').value = currentLocation || 'Manual Update';
            document.getElementById('modalLoadRef').innerText = trackingUuid;
            
            const modal = new bootstrap.Modal(document.getElementById('positionModal'));
            modal.show();
            
            setTimeout(() => {
                if (positionMap) { positionMap.remove(); positionMap = null; }
                
                positionMap = L.map('positionMap').setView([currentLat, currentLng], 8);
                L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png').addTo(positionMap);
                
                positionMarker = L.marker([currentLat, currentLng], { draggable: true }).addTo(positionMap);
                
                positionMarker.on('dragend', function(e) {
                    const pos = e.target.getLatLng();
                    document.getElementById('modalLat').value = pos.lat.toFixed(6);
                    document.getElementById('modalLng').value = pos.lng.toFixed(6);
                });
                
                positionMap.on('click', function(e) {
                    const lat = e.latlng.lat;
                    const lng = e.latlng.lng;
                    positionMarker.setLatLng([lat, lng]);
                    document.getElementById('modalLat').value = lat.toFixed(6);
                    document.getElementById('modalLng').value = lng.toFixed(6);
                });
                
                const form = document.getElementById('positionForm');
                form.action = '/dashboard/update_position/' + loadId;
            }, 450);
        }
        
        document.getElementById('positionModal').addEventListener('hidden.bs.modal', function () {
            if (positionMap) {
                positionMap.remove();
                positionMap = null;
                positionMarker = null;
            }
        });
    </script>
</body>
</html>
"""

BROKER_TRACK_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Broker Tracking - Load #{{ load.broker_load_ref }}</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
    <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
    <style>
        body { background-color: #f8f9fa; }
        #map { height: 520px; width: 100%; border-radius: 12px; box-shadow: 0 4px 15px rgba(0,0,0,0.12); }
        .info-card { background: white; border-radius: 12px; padding: 24px; box-shadow: 0 2px 10px rgba(0,0,0,0.06); }
    </style>
</head>
<body>
    <div class="container py-4">
        <div class="d-flex justify-content-between align-items-center mb-4">
            <div>
                <span class="text-uppercase text-muted small d-block">Carrier Portal</span>
                <h2 class="fw-bold text-primary mb-0">{{ carrier_name }}</h2>
            </div>
            <div class="text-end">
                <span class="badge bg-primary fs-6 px-3 py-2">Status: <span id="status-badge">{{ load.status }}</span></span>
            </div>
        </div>

        <div class="row g-4">
            <div class="col-lg-8">
                <div id="map"></div>
            </div>
            <div class="col-lg-4">
                <div class="info-card mb-3">
                    <h5 class="fw-bold border-bottom pb-3 mb-3">Load Specification</h5>
                    <p class="mb-2"><strong>Load Reference:</strong> {{ load.broker_load_ref }}</p>
                    <p class="mb-2"><strong>Broker:</strong> {{ load.broker_company }}</p>
                    <p class="mb-2"><strong>Origin:</strong> {{ load.origin }}</p>
                    <p class="mb-3"><strong>Destination:</strong> {{ load.destination }}</p>
                    
                    {% if load.pickup_date or load.delivery_date %}
                    <div class="border-top pt-3 mt-2 small">
                        {% if load.pickup_date %}<div class="mb-1"><strong>Pickup Date:</strong> {{ load.pickup_date }}</div>{% endif %}
                        {% if load.delivery_date %}<div><strong>Delivery Date:</strong> {{ load.delivery_date }}</div>{% endif %}
                    </div>
                    {% endif %}
                </div>
                
                <div class="info-card">
                    <h5 class="fw-bold border-bottom pb-3 mb-3">Real-Time Telematics</h5>
                    <p class="mb-2"><strong>Truck / Trailer:</strong> {{ load.truck_number or 'N/A' }} / {{ load.trailer_number or 'N/A' }}</p>
                    <p class="mb-2"><strong>Driver:</strong> {{ load.driver_name or 'N/A' }}{% if load.driver_phone %} • {{ load.driver_phone }}{% endif %}</p>
                    <p class="mb-0"><strong>Current Location:</strong> <span id="location-text" class="fw-semibold text-success">{{ load.last_location_name }}</span></p>
                    <small class="text-muted">Position updates automatically every few seconds</small>
                    <div class="mt-3 pt-3 border-top small text-muted">
                        Last updated: <span id="time-text">{{ load.updated_at }}</span>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
        var startLat = {{ load.current_lat }};
        var startLng = {{ load.current_lng }};
        var routeGeometry = {{ load.route_coords | tojson }};
        var trackingUuid = "{{ load.tracking_uuid }}";
        var initialStatus = "{{ load.status }}";

        var map = L.map('map').setView([startLat, startLng], 6);
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
            attribution: '&copy; OpenStreetMap contributors'
        }).addTo(map);

        var truckMarker = L.marker([startLat, startLng]).addTo(map)
            .bindPopup("<b>ZIP DELIVERY SERVICES</b><br>En route to destination.")
            .openPopup();

        if (routeGeometry && routeGeometry.length > 0) {
            var polylinePoints = routeGeometry.map(c => [c[1], c[0]]);
            var polyline = L.polyline(polylinePoints, {color: '#3867d6', weight: 6, opacity: 0.75}).addTo(map);
            map.fitBounds(polyline.getBounds(), { padding: [40, 40] });
        }

        if (initialStatus !== 'Done') {
            setInterval(function() {
                fetch('/api/track/' + trackingUuid)
                    .then(r => r.json())
                    .then(data => {
                        truckMarker.setLatLng([data.current_lat, data.current_lng]);
                        document.getElementById('status-badge').innerText = data.status;
                        document.getElementById('location-text').innerText = data.last_location_name;
                        document.getElementById('time-text').innerText = data.updated_at;
                    });
            }, 3000);
        } else {
            setTimeout(() => {
                const loc = document.getElementById('location-text');
                if (loc) loc.innerHTML += ' <span class="badge bg-secondary ms-2">Final</span>';
            }, 600);
        }
    </script>
</body>
</html>
"""

# ==============================================================================
# 6. RUN
# ==============================================================================
if __name__ == '__main__':
    with app.app_context():
        create_initial_data()
app.run(host='0.0.0.0', port=80, threaded=True)
