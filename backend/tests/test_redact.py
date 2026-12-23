from app.utils.redact import mask_url_credentials


def test_masks_user_and_password():
    assert (
        mask_url_credentials("https://user:secret@proxy.example.com:33335")
        == "https://***@proxy.example.com:33335"
    )


def test_masks_inside_longer_text():
    text = "使用代理: http://u:p@1.2.3.4:80 获取字幕"
    assert mask_url_credentials(text) == "使用代理: http://***@1.2.3.4:80 获取字幕"


def test_keeps_url_without_credentials():
    assert mask_url_credentials("https://proxy.example.com:8080") == "https://proxy.example.com:8080"


def test_handles_none_and_empty():
    assert mask_url_credentials(None) == "None"
    assert mask_url_credentials("") == ""
