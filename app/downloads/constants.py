DOWNLOADS_USER_AGENT = "AeroFoil/Downloads"
UNSUPPORTED_CLIENT_TYPE_MESSAGE = "Unsupported client type."
UNSUPPORTED_DOWNLOAD_PROTOCOL_MESSAGE = "Unsupported download protocol."
SHARED_FOLDER_ERROR = (
    "the torrent has no folder of its own, only the client's shared save folder. "
    "Add it again with a subfolder so it can be imported"
)


class DownloadClientError(RuntimeError):
    """The download client could not be polled.

    Listing functions raise this instead of returning an empty list, so callers
    never mistake an unreachable client for one with no downloads.
    """
