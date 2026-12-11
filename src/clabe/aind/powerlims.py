"""Settings for the PowerLIMS API (https://github.com/AllenInstitute/powerlims-api), shared by its clients."""

from typing import ClassVar

from ..settings import ServiceSettings


class PowerLimsApiSettings(ServiceSettings):
    """Where the PowerLIMS API is, read from the ``powerlims_api`` section of ``clabe.yml``."""

    __yml_section__: ClassVar[str | None] = "powerlims_api"

    base_url: str = "https://lpcf1d2778.execute-api.us-west-2.amazonaws.com/v1/"
    timeout: float = 10
