from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional
from src.models.job import Job


class BaseJobScraper(ABC):
    """Abstract Base Class for platform-specific job scrapers."""

    def __init__(self, platform_name: str):
        self.platform_name = platform_name

    @abstractmethod
    def search_jobs(
        self,
        keywords: List[str],
        locations: List[str],
        limit: int = 25,
        experience_years: Optional[float] = None
    ) -> List[Job]:
        """Search for jobs matching keywords and locations on the platform."""
        pass
