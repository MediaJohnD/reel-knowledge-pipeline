from reel_pipeline.downloader import PostUnavailableError, _yt_dlp_error


def test_marketplace_redirect_is_permanent():
    cause = Exception("ERROR: Unsupported URL: https://www.facebook.com/marketplace/item/1/")
    assert isinstance(_yt_dlp_error("failed", cause), PostUnavailableError)


def test_login_redirect_keeps_normal_retries():
    cause = Exception("ERROR: Unsupported URL: https://www.facebook.com/login/?next=x")
    assert not isinstance(_yt_dlp_error("failed", cause), PostUnavailableError)


def test_marketplace_login_wall_is_permanent():
    cause = Exception(
        "ERROR: Unsupported URL: https://www.facebook.com/login/?next=%2Fmarketplace%2F"
    )
    assert isinstance(_yt_dlp_error("failed", cause), PostUnavailableError)
