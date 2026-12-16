import pytest
from pydantic import ValidationError

from app.schemas.admin_site_content import AdminSiteAboutUpdateRequest


def test_about_allows_ten_photos_and_rejects_eleven() -> None:
    assert len(AdminSiteAboutUpdateRequest(photo_asset_ids=list(range(1, 11))).photo_asset_ids) == 10
    with pytest.raises(ValidationError):
        AdminSiteAboutUpdateRequest(photo_asset_ids=list(range(1, 12)))
