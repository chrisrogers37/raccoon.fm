"""The person (users) holds no Spotify account: their workspace's Spotify connection does."""

import sqlalchemy as sa

from raccoon.models.db import SpotifyConnection, User, db

SPOTIFY_COLUMNS = {"spotify_id", "country", "spotify_product", "spotify_uri", "encrypted_refresh_token"}


def test_users_has_none_of_the_spotify_columns():
    assert not SPOTIFY_COLUMNS & set(User.__table__.columns.keys())


def test_the_spotify_connection_has_them():
    assert SPOTIFY_COLUMNS <= set(SpotifyConnection.__table__.columns.keys())


def test_a_database_built_from_the_models_has_them_on_the_connection_only():
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            db.metadata.create_all(connection)
            inspector = sa.inspect(connection)
            users = {column["name"] for column in inspector.get_columns("users")}
            connections = {column["name"] for column in inspector.get_columns("spotify_connections")}
    finally:
        engine.dispose()
    assert not SPOTIFY_COLUMNS & users
    assert SPOTIFY_COLUMNS <= connections
