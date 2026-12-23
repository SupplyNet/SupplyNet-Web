import os
from dotenv import load_dotenv
from urllib.parse import quote_plus
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager
from flask_bcrypt import Bcrypt

# Load .env from sn_app package directory as well as current working directory
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))
load_dotenv()

db = SQLAlchemy()
login_manager = LoginManager() 
bcrypt = Bcrypt()

def create_app():
    app = Flask(__name__, template_folder='templates')
    
    db_user = 'LFqjhSUwpQs31RP.root'
    db_password = quote_plus(os.getenv('DB_PASSWORD', ''))
    db_host = 'gateway01.ap-northeast-1.prod.aws.tidbcloud.com'
    db_port = 4000
    db_name = 'supplynet'

    app.config['SQLALCHEMY_DATABASE_URI'] = (
        f'mysql+pymysql://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}'
    )

    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'connect_args': {
        'ssl': {
            'ca': r'C:\path\to\isrgrootx1.pem'
        },
        'ssl_verify_cert': True,
        'ssl_verify_identity': True
    },
    'pool_pre_ping': True,
    'pool_recycle': 300,
    }

   
    #app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///./blueprints.db'
    app.config['SECRET_KEY'] = 'some-secret-key'
  
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    # Initialize extensions with app context
    db.init_app(app)
    login_manager.init_app(app)
    bcrypt.init_app(app)
    
    # ------------------------------------------------------------------
    # Import models for Flask-Migrate tracking
    # ------------------------------------------------------------------
    from sn_app.blueprints.auth.models import User, Note
    from sn_app.blueprints.shipment.models import (
        Truck,
        Shipment,
        CargoDocument,
        Route,
        TripCityCheckpoint,
        GPSUpdate,
        Disruption,
        RerouteLog
    )

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, user_id)

    # ------------------------------------------------------------------
    # Import and register blueprints
    # ------------------------------------------------------------------
    from sn_app.blueprints.core.routes import core
    from sn_app.blueprints.auth.routes import auth
    from sn_app.blueprints.shipment.routes import shipment

    app.register_blueprint(core, url_prefix='/')
    app.register_blueprint(auth, url_prefix='/auth')
    app.register_blueprint(shipment, url_prefix='/shipment')

    # Initialize Flask-Migrate
    Migrate(app, db)
    
    return app