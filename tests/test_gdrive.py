import io
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
import gdrive_reader as gdr

ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"


@pytest.mark.parametrize("link", [
    f"https://drive.google.com/file/d/{ID}/view?usp=sharing",
    f"https://drive.google.com/file/d/{ID}",
    f"https://drive.google.com/file/u/0/d/{ID}/view",
    f"https://drive.google.com/open?id={ID}",
    f"drive.google.com/file/d/{ID}/view",
    f"  https://drive.google.com/file/d/{ID}/edit  ",
])
def test_valid_links(link):
    assert gdr.extract_drive_file_id(link) == ID


@pytest.mark.parametrize("link", [
    "", "hello", f"https://docs.google.com/document/d/{ID}/edit",
    f"https://drive.google.com.evil.com/file/d/{ID}/view",
    f"https://evil.com/?next=https://drive.google.com/file/d/{ID}",
    f"https://user:pass@drive.google.com/file/d/{ID}/view",
    f"https://drive.google.com/drive/folders/{ID}",
    "https://drive.google.com/file/d/short/view",
    f"https://drive.google.com/file/d/{ID}<script>/view",
    f"ftp://drive.google.com/file/d/{ID}",
    f"https://drive.google.com:8443/file/d/{ID}",
    f"https://drive.google.com/open?id={ID}&id=other123456789",
])
def test_invalid_links(link):
    with pytest.raises(gdr.DriveLicenceError) as e:
        gdr.extract_drive_file_id(link)
    assert e.value.code == "invalid_link"


def _img(fmt):
    b = io.BytesIO(); Image.new("RGB", (60, 40), "white").save(b, format=fmt); return b.getvalue()


def test_detect_file_type_by_content():
    assert gdr.detect_file_type(_img("JPEG")) == "jpg"
    assert gdr.detect_file_type(_img("PNG")) == "png"
    assert gdr.detect_file_type(_img("WEBP")) == "webp"
    assert gdr.detect_file_type(b"%PDF-1.4 ...") == "pdf"
    assert gdr.detect_file_type(b"<html>not a licence</html>") is None
    assert gdr.detect_file_type(_img("GIF")) is None


class _HttpErr(Exception):
    def __init__(self, status):
        super().__init__(f"HttpError {status}")
        self.resp = MagicMock(status=status)


def _service(meta=None, data=b"", meta_error=None):
    files = MagicMock()
    if meta_error:
        files.get.return_value.execute.side_effect = meta_error
    else:
        files.get.return_value.execute.return_value = meta
    files.get_media.return_value.execute.return_value = data
    svc = MagicMock(); svc.files.return_value = files
    return svc, files


def test_fetch_ok_uses_only_the_file_id():
    jpg = _img("JPEG")
    svc, files = _service({"id": ID, "name": "dummy licence.jpg", "mimeType": "image/jpeg", "size": str(len(jpg))}, jpg)
    data, kind, name, parents = gdr.fetch_licence_file(svc, ID)
    assert data == jpg and kind == "jpg" and name == "dummy licence.jpg"
    assert files.get.call_args.kwargs["fileId"] == ID
    assert files.get_media.call_args.kwargs["fileId"] == ID


@pytest.mark.parametrize("status,code", [(404, "not_shared"), (403, "not_shared"), (500, "drive_error")])
def test_fetch_errors(status, code):
    svc, _ = _service(meta_error=_HttpErr(status))
    with pytest.raises(gdr.DriveLicenceError) as e:
        gdr.fetch_licence_file(svc, ID)
    assert e.value.code == code


def test_fetch_rejects_too_large_before_download():
    svc, files = _service({"id": ID, "name": "big.jpg", "mimeType": "image/jpeg", "size": str(11 * 1024 * 1024)})
    with pytest.raises(gdr.DriveLicenceError) as e:
        gdr.fetch_licence_file(svc, ID)
    assert e.value.code == "too_large"
    files.get_media.assert_not_called()


def test_fetch_rejects_wrong_type_by_content_and_google_docs():
    svc, _ = _service({"id": ID, "name": "licence.jpg", "mimeType": "image/jpeg", "size": "30"}, b"<html>fake</html>")
    with pytest.raises(gdr.DriveLicenceError) as e:
        gdr.fetch_licence_file(svc, ID)
    assert e.value.code == "wrong_type"
    svc, _ = _service({"id": ID, "name": "doc", "mimeType": "application/vnd.google-apps.document"})
    with pytest.raises(gdr.DriveLicenceError) as e:
        gdr.fetch_licence_file(svc, ID)
    assert e.value.code == "wrong_type"


def test_service_account_loading(tmp_path, monkeypatch):
    monkeypatch.delenv("GDRIVE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("GDRIVE_SERVICE_ACCOUNT_FILE", raising=False)
    info = {"type": "service_account", "client_email": "reader@example.iam.gserviceaccount.com"}
    assert gdr.load_service_account_info(json.dumps(info)) == info
    assert gdr.load_service_account_info({"type": "service_account"})["type"] == "service_account"
    f = tmp_path / "key.json"; f.write_text(json.dumps(info))
    assert gdr.load_service_account_info(None, str(f)) == info
    monkeypatch.setenv("GDRIVE_SERVICE_ACCOUNT_FILE", str(f))
    assert gdr.load_service_account_info() == info
    assert gdr.load_service_account_info('{"type": "user"}') is None
    assert gdr.load_service_account_info("not json") is None


def test_app_handler_auth_and_reader():
    import streamlit as st
    import streamlit_app as sa
    jpg = _img("JPEG")
    svc, _ = _service({"id": ID, "name": "dummy.jpg", "mimeType": "image/jpeg", "size": str(len(jpg))}, jpg)
    link = f"https://drive.google.com/file/d/{ID}/view"
    st.session_state.clear()
    with pytest.raises(gdr.DriveLicenceError) as e:
        sa.fetch_licence_from_drive(link)
    assert e.value.code == "not_authorised"
    st.session_state.authenticated = True
    st.session_state.user_email = "staff@example.com"
    fields = {"forename": "JANE", "surname": "DUMMY", "licence": "DUMMY812151J99AB", "expiry": "01/01/2030"}
    with patch.object(sa, "_drive_account_info", return_value={"type": "service_account"}), \
         patch.object(sa, "_drive_service_cached", return_value=svc), \
         patch.object(sa, "scan_licence", return_value=(fields, "Azure AI")) as scan:
        res = sa.fetch_licence_from_drive(link)
    assert res["fields"] == fields and res["bytes"] == jpg
    assert scan.call_args.args[0].getvalue() == jpg          # the normal reader got the file
    with patch.object(sa, "_drive_account_info", return_value={"type": "service_account"}), \
         patch.object(sa, "_drive_service_cached", return_value=svc), \
         patch.object(sa, "scan_licence", return_value=({}, "Azure AI")):
        with pytest.raises(gdr.DriveLicenceError) as e:
            sa.fetch_licence_from_drive(link)
    assert e.value.code == "unreadable"
    with patch.object(sa, "_drive_account_info", return_value=None):
        with pytest.raises(gdr.DriveLicenceError) as e:
            sa.fetch_licence_from_drive(link)
    assert e.value.code == "not_configured"


def test_reg_from_folder_names():
    import streamlit_app as sa
    look = lambda t: (sa.find_fleet_vehicle(t) or {}).get("reg")
    # licence in a sub-folder of the car folder
    assert gdr.reg_from_folder_names(["Israr returned on 17:10:26", "WR16 UED", "Mercedes", "allcars"], look) == "WR16 UED"
    # licence directly in the car folder, under a model folder
    assert gdr.reg_from_folder_names(["KO18 HKE", "VITO", "allcars"], look) == "KO18 HKE"
    # no spaces / lower case / O-vs-0 look-alike
    assert gdr.reg_from_folder_names(["sf19wpw"], look) == "SF19 WPW"
    assert gdr.reg_from_folder_names(["EK70 A00"], look) == "EK70 AOO"
    # a fleet car further up beats a reg-looking name that isn't in the fleet
    assert gdr.reg_from_folder_names(["AB12 CDE", "KN73 XLB"], look) == "KN73 XLB"
    # not in the fleet: still returned so it can be filled in
    assert gdr.reg_from_folder_names(["scans", "AB12CDE"], look) == "AB12 CDE"
    # nothing reg-like
    assert gdr.reg_from_folder_names(["Israr returned on 17:10:26", "Computers"], look) == ""


def test_folder_names_walks_up_until_not_visible():
    tree = {"f1": {"name": "Israr returned on 17:10:26", "parents": ["f2"]},
            "f2": {"name": "WR16 UED", "parents": ["f3"]},
            "f3": {"name": "Mercedes", "parents": ["hidden"]}}
    files = MagicMock()
    def get(fileId, **k):
        req = MagicMock()
        if fileId in tree:
            req.execute.return_value = tree[fileId]
        else:
            req.execute.side_effect = _HttpErr(404)
        return req
    files.get.side_effect = get
    svc = MagicMock(); svc.files.return_value = files
    assert gdr.folder_names(svc, ["f1"]) == ["Israr returned on 17:10:26", "WR16 UED", "Mercedes"]


def test_app_handler_returns_reg_from_folder():
    import streamlit as st
    import streamlit_app as sa
    jpg = _img("JPEG")
    st.session_state.clear()
    st.session_state.authenticated = True
    st.session_state.user_email = "staff@example.com"
    svc, _ = _service({"id": ID, "name": "dummy.jpg", "mimeType": "image/jpeg", "size": str(len(jpg)), "parents": ["p1"]}, jpg)
    fields = {"forename": "JANE", "surname": "DUMMY", "licence": "DUMMY812151J99AB"}
    with patch.object(sa, "_drive_account_info", return_value={"type": "service_account"}), \
         patch.object(sa, "_drive_service_cached", return_value=svc), \
         patch.object(sa, "scan_licence", return_value=(fields, "Azure AI")), \
         patch.object(sa.gdr, "folder_names", return_value=["returned", "KO18 HKE", "VITO"]):
        res = sa.fetch_licence_from_drive(f"https://drive.google.com/file/d/{ID}/view")
    assert res["reg"] == "KO18 HKE"
