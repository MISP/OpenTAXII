import argparse
import datetime
import uuid

import structlog
import yaml

from opentaxii.cli import app
from opentaxii.entities import Account
from opentaxii.local import context
from opentaxii.persistence.exceptions import DoesNotExistError
from opentaxii.utils import sync_conf_dict_into_db

log = structlog.getLogger(__name__)

local_admin = Account(id=None, username="local-admin", permissions={}, is_admin=True)


def sync_data_configuration():
    parser = argparse.ArgumentParser(
        description="Create services/collections/accounts",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("config", help="YAML file with data configuration")
    parser.add_argument(
        "-f",
        "--force-delete",
        dest="force_deletion",
        action="store_true",
        help=(
            "force deletion of collections and their content blocks "
            "if collection is not defined in configuration file"
        ),
        required=False,
    )
    args = parser.parse_args()
    with open(args.config) as stream:
        config = yaml.safe_load(stream=stream)

    with app.app_context():
        # run as admin with full access
        context.account = local_admin
        sync_conf_dict_into_db(
            app.taxii_server, config, force_collection_deletion=args.force_deletion
        )


def delete_content_blocks():

    parser = argparse.ArgumentParser(
        description=(
            "Delete content blocks from specified collections "
            "with timestamp labels matching defined time window"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-c",
        "--collection",
        action="append",
        dest="collection",
        help="Collection to remove content blocks from",
        required=True,
    )
    parser.add_argument(
        "-m",
        "--with-messages",
        dest="delete_inbox_messages",
        action="store_true",
        help=("delete inbox messages associated with deleted content blocks"),
        required=False,
    )
    parser.add_argument(
        "--begin",
        dest="begin",
        help="exclusive beginning of time window as ISO8601 formatted date",
        required=True,
    )
    parser.add_argument(
        "--end",
        dest="end",
        help="inclusive ending of time window as ISO8601 formatted date",
    )

    args = parser.parse_args()
    with app.app_context():
        start_time = args.begin
        end_time = args.end
        for collection in args.collection:
            app.taxii_server.servers.taxii1.persistence.delete_content_blocks(
                collection,
                with_messages=args.delete_inbox_messages,
                start_time=start_time,
                end_time=end_time,
            )


def add_api_root():
    """CLI command to add taxii2 api root to database."""
    parser = argparse.ArgumentParser(
        description=("Add a new taxii2 ApiRoot object."),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-t", "--title", required=True, help="Title of the api root")
    parser.add_argument(
        "-d", "--description", required=False, help="Description of the api root"
    )
    parser.add_argument(
        "--default", action="store_true", help="Set as default api root"
    )
    parser.add_argument("--public", action="store_true", help="Set as default api root")
    parser.add_argument(
        "-i",
        "--id",
        required=False,
        help="The UUID to assign else a UUID4 is generated",
    )

    args = parser.parse_args()

    if args.id is not None:
        uuid.UUID(args.id)

    with app.app_context():
        app.taxii_server.servers.taxii2.persistence.api.add_api_root(
            title=args.title,
            description=args.description,
            default=args.default,
            is_public=args.public,
            api_root_id=args.id,
        )


def add_collection():
    """CLI command to add taxii2 collection to database."""
    existing_api_root_ids = [
        str(api_root.id)
        for api_root in app.taxii_server.servers.taxii2.persistence.api.get_api_roots()
    ]
    parser = argparse.ArgumentParser(
        description=("Add a new taxii2 Collection object."),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-r",
        "--rootid",
        choices=existing_api_root_ids,
        required=True,
        help="Api root id of the collection",
    )
    parser.add_argument("-t", "--title", required=True, help="Title of the collection")
    parser.add_argument(
        "-d", "--description", required=False, help="Description of the collection"
    )
    parser.add_argument("-a", "--alias", required=False, help="alias of the collection")
    parser.add_argument(
        "--public", action="store_true", help="allow public read access"
    )
    parser.add_argument(
        "--public-write", action="store_true", help="allow public write access"
    )
    parser.set_defaults(public=False)

    args = parser.parse_args()
    with app.app_context():
        app.taxii_server.servers.taxii2.persistence.api.add_collection(
            api_root_id=args.rootid,
            title=args.title,
            description=args.description,
            alias=args.alias,
            is_public=args.public,
            is_public_write=args.public_write,
        )


def collection_cleanup():
    """Preview or apply retention rules to a local TAXII 2.1 collection."""
    parser = argparse.ArgumentParser(
        description=(
            "Clean up stored TAXII 2.1 object versions by date added. "
            "By default a version must match all supplied rules."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "-r", "--rootid", required=True, type=uuid.UUID, help="API root UUID"
    )
    parser.add_argument(
        "-c", "--collection", required=True, help="Collection UUID or alias"
    )
    parser.add_argument(
        "--before",
        type=datetime.datetime.fromisoformat,
        help="Match versions added before this ISO 8601 timestamp with time zone",
    )
    parser.add_argument(
        "--keep",
        type=int,
        metavar="N",
        help="Match versions outside the newest N in the collection",
    )
    parser.add_argument(
        "--match-any",
        action="store_true",
        help="Match either rule, even if this leaves fewer than N versions",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument(
        "--apply", action="store_true", help="Permanently delete matching versions"
    )
    args = parser.parse_args()
    if args.before is None and args.keep is None:
        parser.error("specify --before or --keep")
    if args.before is not None and args.before.utcoffset() is None:
        parser.error("--before must include a time zone, e.g. 2026-01-01T00:00:00Z")
    if args.keep is not None and args.keep < 1:
        parser.error("--keep must be a positive integer")

    with app.app_context():
        previous = getattr(context, "account", None)
        context.account = local_admin
        try:
            count = app.taxii_server.servers.taxii2.persistence.cleanup_collection(
                args.rootid,
                args.collection,
                before=args.before,
                keep=args.keep,
                match_any=args.match_any,
                dry_run=not args.apply,
            )
        except DoesNotExistError:
            parser.error(
                f"collection {args.collection!r} not found in root {args.rootid}"
            )
        finally:
            context.account = previous
    action = "Deleted" if args.apply else "Dry run: would delete"
    print(f"{action} {count} object version(s) from {args.collection}")


def job_cleanup():
    """CLI command to clean up taxii2 job logs that are >24h old."""
    number_removed = app.taxii_server.servers.taxii2.persistence.api.job_cleanup()
    print(f"{number_removed} removed")
