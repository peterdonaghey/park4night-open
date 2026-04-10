"""
Database adapter layer.

Provides a framework-agnostic interface for place/comment storage.
Currently implements DynamoDB. To swap backends, implement the same interface
in a new adapter and change the import.

DynamoDB Table Design:
  Table: open-camp-places
    PK: place_id (N)  — unique place ID
    GSI1: country-rating-index
      PK: country (S)
      SK: rating (N)
    GSI2: geohash-index
      PK: geohash4 (S)  — 4-char geohash prefix (~40km cells)
      SK: place_id (N)

  Table: open-camp-comments
    PK: place_id (N)
    SK: comment_id (N)

Geohash-based spatial queries:
  - 4-char geohash = ~40km precision, good for map viewport queries
  - To query a bounding box: compute which geohash4 prefixes cover it, query each
  - This avoids the need for a full geospatial index
"""

import json
from dataclasses import dataclass, field, asdict
from typing import Optional, Protocol


# --- Domain types (framework-agnostic) ---

@dataclass
class Place:
    id: int
    latitude: float
    longitude: float
    category: str
    name: str = ""
    description: str = ""
    address: str = ""
    country: str = ""
    rating: float = 0.0
    reviews: int = 0
    height_limit: Optional[float] = None
    price_low: Optional[float] = None
    price_high: Optional[float] = None
    capacity: Optional[int] = None
    created: str = ""
    geohash4: str = ""

    def to_dict(self):
        d = asdict(self)
        return {k: v for k, v in d.items() if v is not None and v != "" and v != 0}


@dataclass
class Comment:
    id: int
    place_id: int
    user_name: str = ""
    rating: float = 0.0
    text: str = ""
    created: str = ""


# --- Geohash utility ---

BASE32 = '0123456789bcdefghjkmnpqrstuvwxyz'

def encode_geohash(lat, lon, precision=4):
    """Encode lat/lon to geohash string."""
    lat_range = [-90.0, 90.0]
    lon_range = [-180.0, 180.0]
    geohash = []
    bit = 0
    ch = 0
    even = True

    while len(geohash) < precision:
        if even:
            mid = (lon_range[0] + lon_range[1]) / 2
            if lon >= mid:
                ch |= (1 << (4 - bit))
                lon_range[0] = mid
            else:
                lon_range[1] = mid
        else:
            mid = (lat_range[0] + lat_range[1]) / 2
            if lat >= mid:
                ch |= (1 << (4 - bit))
                lat_range[0] = mid
            else:
                lat_range[1] = mid
        even = not even
        bit += 1
        if bit == 5:
            geohash.append(BASE32[ch])
            bit = 0
            ch = 0

    return ''.join(geohash)


def geohash_neighbors(gh):
    """Get the 8 neighboring geohashes + self for bounding box coverage."""
    # Simplified: for viewport queries, compute geohash for each corner
    # and query all unique prefixes. This is a helper for the adapter.
    return [gh]  # TODO: expand for production


# --- Adapter interface ---

class PlaceStore(Protocol):
    def put_place(self, place: Place) -> None: ...
    def get_place(self, place_id: int) -> Optional[Place]: ...
    def query_by_geohash(self, geohash4: str, limit: int = 200) -> list[Place]: ...
    def query_by_country(self, country: str, min_rating: float = 0, limit: int = 200) -> list[Place]: ...


# --- DynamoDB adapter ---

class DynamoPlaceStore:
    """DynamoDB implementation of PlaceStore."""

    PLACES_TABLE = "open-camp-places"
    COMMENTS_TABLE = "open-camp-comments"

    def __init__(self, boto3_resource=None):
        if boto3_resource is None:
            import boto3
            self.dynamodb = boto3.resource('dynamodb')
        else:
            self.dynamodb = boto3_resource
        self._places_table = None
        self._comments_table = None

    @property
    def places_table(self):
        if self._places_table is None:
            self._places_table = self.dynamodb.Table(self.PLACES_TABLE)
        return self._places_table

    @property
    def comments_table(self):
        if self._comments_table is None:
            self._comments_table = self.dynamodb.Table(self.COMMENTS_TABLE)
        return self._comments_table

    def put_place(self, place: Place):
        self.places_table.put_item(Item=place.to_dict())

    def get_place(self, place_id: int) -> Optional[Place]:
        resp = self.places_table.get_item(Key={"id": place_id})
        item = resp.get("Item")
        if not item:
            return None
        return Place(**{k: v for k, v in item.items() if k in Place.__dataclass_fields__})

    def query_by_geohash(self, geohash4: str, limit: int = 200) -> list[Place]:
        from boto3.dynamodb.conditions import Key
        resp = self.places_table.query(
            IndexName="geohash-index",
            KeyConditionExpression=Key("geohash4").eq(geohash4),
            Limit=limit,
        )
        return [Place(**{k: v for k, v in item.items() if k in Place.__dataclass_fields__})
                for item in resp.get("Items", [])]

    def query_by_country(self, country: str, min_rating: float = 0, limit: int = 200) -> list[Place]:
        from boto3.dynamodb.conditions import Key
        resp = self.places_table.query(
            IndexName="country-rating-index",
            KeyConditionExpression=Key("country").eq(country) & Key("rating").gte(min_rating),
            Limit=limit,
            ScanIndexForward=False,
        )
        return [Place(**{k: v for k, v in item.items() if k in Place.__dataclass_fields__})
                for item in resp.get("Items", [])]

    def put_comment(self, comment: Comment):
        self.comments_table.put_item(Item=asdict(comment))

    def get_comments(self, place_id: int, limit: int = 50) -> list[Comment]:
        from boto3.dynamodb.conditions import Key
        resp = self.comments_table.query(
            KeyConditionExpression=Key("place_id").eq(place_id),
            Limit=limit,
        )
        return [Comment(**{k: v for k, v in item.items() if k in Comment.__dataclass_fields__})
                for item in resp.get("Items", [])]

    @classmethod
    def create_tables_cli(cls):
        """Print AWS CLI commands to create the tables."""
        return f"""
# Create places table
aws dynamodb create-table \\
  --table-name {cls.PLACES_TABLE} \\
  --attribute-definitions \\
    AttributeName=id,AttributeType=N \\
    AttributeName=country,AttributeType=S \\
    AttributeName=rating,AttributeType=N \\
    AttributeName=geohash4,AttributeType=S \\
  --key-schema AttributeName=id,KeyType=HASH \\
  --global-secondary-indexes \\
    '[
      {{
        "IndexName": "country-rating-index",
        "KeySchema": [{{"AttributeName":"country","KeyType":"HASH"}},{{"AttributeName":"rating","KeyType":"RANGE"}}],
        "Projection": {{"ProjectionType":"ALL"}},
        "ProvisionedThroughput": {{"ReadCapacityUnits":5,"WriteCapacityUnits":5}}
      }},
      {{
        "IndexName": "geohash-index",
        "KeySchema": [{{"AttributeName":"geohash4","KeyType":"HASH"}},{{"AttributeName":"id","KeyType":"RANGE"}}],
        "Projection": {{"ProjectionType":"ALL"}},
        "ProvisionedThroughput": {{"ReadCapacityUnits":5,"WriteCapacityUnits":5}}
      }}
    ]' \\
  --provisioned-throughput ReadCapacityUnits=5,WriteCapacityUnits=5

# Create comments table
aws dynamodb create-table \\
  --table-name {cls.COMMENTS_TABLE} \\
  --attribute-definitions \\
    AttributeName=place_id,AttributeType=N \\
    AttributeName=comment_id,AttributeType=N \\
  --key-schema \\
    AttributeName=place_id,KeyType=HASH \\
    AttributeName=comment_id,KeyType=RANGE \\
  --provisioned-throughput ReadCapacityUnits=5,WriteCapacityUnits=5
"""


if __name__ == "__main__":
    print(DynamoPlaceStore.create_tables_cli())
