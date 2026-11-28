import csv
import math
from pathlib import Path


class GeoNames:
    """Nearest populated place from an operator-installed GeoNames cities file."""

    def __init__(self, root):
        self.root = Path(root) / "models" / "geonames"
        self.cache = None
        self.signature = None
        self.cities_by_region = {}
        self.cities_by_county = {}
        self.dc_capital = None

    @property
    def version(self):
        path = self.root / "cities500.txt"
        if not path.is_file():
            return "geonames:missing"
        files = [path, self.root / "admin1CodesASCII.txt", self.root / "countryInfo.txt"]
        return "geonames:2:" + ":".join(
            f"{file.stat().st_size}:{file.stat().st_mtime_ns}" if file.exists() else "missing"
            for file in files)

    def lookup(self, latitude, longitude):
        if latitude is None or longitude is None:
            return {"country": None, "region": None, "city": None}
        signature = self.version
        if signature == "geonames:missing":
            raise RuntimeError("GeoNames missing: provision cities500.txt under models/geonames")
        if self.signature != signature:
            regions, countries = {}, {}
            admin = self.root / "admin1CodesASCII.txt"
            if admin.exists():
                with admin.open(encoding="utf-8") as file:
                    regions = {r[0]: r[1] for r in csv.reader(file, delimiter="\t") if len(r) >= 2}
            country = self.root / "countryInfo.txt"
            if country.exists():
                with country.open(encoding="utf-8") as file:
                    countries = {r[0]: r[4] for r in csv.reader(file, delimiter="\t")
                                 if len(r) >= 5 and not r[0].startswith("#")}
            places, cities_by_region, cities_by_county = [], {}, {}
            dc_capital = None
            with (self.root / "cities500.txt").open(encoding="utf-8") as file:
                for row in csv.reader(file, delimiter="\t"):
                    if len(row) >= 15:
                        place = (math.radians(float(row[4])), math.radians(float(row[5])),
                                 countries.get(row[8], row[8]),
                                 regions.get(f"{row[8]}.{row[10]}", row[10]), row[1],
                                 row[7], row[8], row[10], row[11])
                        places.append(place)
                        if row[7] != "PPLX":
                            cities_by_region.setdefault((row[8], row[10]), []).append(place)
                            if row[11]:
                                cities_by_county.setdefault((row[8], row[10], row[11]), []).append(place)
                        if row[8] == "US" and row[10] == "DC" and row[7] == "PPLC":
                            dc_capital = place
            if not places:
                raise RuntimeError("GeoNames cities500.txt contains no usable places")
            self.cache, self.signature = places, signature
            self.cities_by_region, self.cities_by_county = cities_by_region, cities_by_county
            self.dc_capital = dc_capital
        lat, lon = math.radians(latitude), math.radians(longitude)
        def distance(place):
            return (math.sin((lat - place[0]) / 2)**2
                    + math.cos(lat) * math.cos(place[0]) * math.sin((lon - place[1]) / 2)**2)
        match = min(self.cache, key=distance)
        if match[6:8] == ("US", "DC"):
            # GeoNames also marks DC neighborhoods as PPL, but the district is one city.
            if self.dc_capital is None:
                raise RuntimeError("GeoNames has no capital for the District of Columbia")
            match = self.dc_capital
        elif match[5] == "PPLX":
            cities = self.cities_by_county.get(match[6:9]) or self.cities_by_region.get(match[6:8])
            if not cities:
                raise RuntimeError(f"GeoNames has no city-level place for {match[6]}.{match[7]}")
            match = min(cities, key=distance)
        return dict(country=match[2], region=match[3], city=match[4])
