# -*- coding: utf-8 -*-
# Copyright © 2017-2018 Dmytro Katyukha <dmytro.katyukha@gmail.com>

#######################################################################
# This Source Code Form is subject to the terms of the Mozilla Public #
# License, v. 2.0. If a copy of the MPL was not distributed with this #
# file, You can obtain one at http://mozilla.org/MPL/2.0/.            #
#######################################################################

"""
CLI Interface to manage local installation of Odoo.
This lib is used by
[odoo-helper-scripts](https://katyukha.gitlab.io/odoo-helper-scripts/)
to provide database management capabilities.
"""
import io
import os
import re
import sys
import json
import atexit
import logging
import zipfile
import functools
import subprocess
import contextlib

import click


# Import odoo package
try:
    # Odoo 10.0+

    # this is required if there are addons installed via setuptools_odoo
    # Also, this needed to make odoo10 work, if running this script with
    # current working directory set to project root
    if sys.version_info.major == 2:
        import pkg_resources
        pkg_resources.declare_namespace('odoo.addons')

    # import odoo itself
    import odoo
    import odoo.release  # to avoid 9.0 with odoo.py on path
except (ImportError, KeyError):
    try:
        # Odoo 9.0 and less versions
        import openerp as odoo
    except ImportError:
        raise

if odoo.release.version_info < (7,):
    raise ImportError(
        "Odoo version %(version)s is not supported!" % {
            'version': odoo.release.version_info,
        })
if odoo.release.version_info > (18,):
    import odoo.modules
    import odoo.service

_logger = logging.getLogger(__name__)

# Color constants
NC = '\x1b[0m'
REDC = '\x1b[31m'
GREENC = '\x1b[32m'
YELLOWC = '\x1b[33m'
BLUEC = '\x1b[34m'
LBLUEC = '\x1b[94m'

# Check Odoo API version
odoo._api_v7 = odoo.release.version_info < (8,)

# Prepare odoo environments
os.putenv('TZ', 'UTC')
os.putenv('PGAPPNAME', 'lodoo')


def get_registry(dbname):
    """ Return registry instance for specified database
        This is compatibility function to support multiple odoo versions
    """
    if odoo._api_v7:
        return odoo.modules.registry.RegistryManager.get(dbname)
    elif odoo.release.version_info < (18,):
        return odoo.registry(dbname)

    return odoo.modules.registry.Registry(dbname)


class LocalRegistry(object):
    """ Simple proxy for Odoo registry.
        Instances of this class represents connection to odoo database.
        For example, you can easilly get instance of
        odoo.api.Environment, by accessing property ``env`` of this class.
    """
    def __init__(self, client, dbname):
        self._client = client
        self._dbname = dbname
        self.registry = get_registry(dbname)

        if self.odoo._api_v7:
            self._cursor = self.registry.db.cursor()
            self._env = None
        elif odoo.release.version_info < (18,):
            self._cursor = self.registry.cursor()
            self._env = self.odoo.api.Environment(
                self._cursor, self.odoo.SUPERUSER_ID, {})
        else:
            self._cursor = self.registry.cursor()
            self._env = self.odoo.api.Environment(
                self._cursor, self.odoo.SUPERUSER_ID, {})

    @property
    def odoo(self):
        """ Representation of odoo module
        """
        return self._client.odoo

    @property
    def env(self):
        """ Reprepsentation of current environment
        """
        if self.odoo._api_v7:
            raise NotImplementedError(
                "Using *env* is not supported for this Odoo version")
        return self._env

    @property
    def cr(self):
        """ Database cursor
        """
        return self.env.cr

    def cursor(self):
        """ Return new database cursor
        """
        if self.odoo._api_v7:
            class CursorWrapper:
                def __init__(self, cr):
                    self._cr = cr

                def __enter__(self):
                    return self._cr

                def __exit__(self, exc_type, exc_value, traceback):
                    if exc_type is None:
                        self._cr.commit()
                    self._cr.close()

                def __getattr__(self, name):
                    return getattr(self._cr, name)

            return CursorWrapper(self.registry.db.cursor())

        return self.registry.cursor()

    def recompute_fields(self, model, fields):
        """ Recompute specifed model fields

            This usualy applicable for stored, field, that was not recomputed
            due to errors in compute method for example.
        """
        Model = self.env[model]
        records = Model.search([])
        for field in fields:
            if odoo.release.version_info < (17,):
                self.env.add_todo(Model._fields[field], records)
            else:
                self.env.add_to_compute(Model._fields[field], records)

        if odoo.release.version_info < (17,):
            Model.recompute()
        else:
            Model.flush_model()

        self.env.cr.commit()

    def recompute_parent_store(self, model):
        """ Recompute parent store

            some times parent left/right was not recomputed after update.
            this method can fix it
        """
        self.env[model]._parent_store_compute()
        self.env.cr.commit()

    def compute_translation_rate(self, lang, addons):
        # ir.translation was removed in Odoo 16.0; translations are now stored
        # as jsonb columns per model field and managed through a new internal
        # API.  Reimplementing this check against the new architecture is
        # non-trivial, so this method is not supported on Odoo 16+.
        if self.odoo.release.version_info >= (16,):
            raise NotImplementedError(
                "compute_translation_rate is not supported for Odoo 16+: "
                "the ir.translation model was removed in 16.0."
            )
        trans = self.env['ir.translation'].search([
            ('module', 'in', addons),
            ('lang', '=', lang),
        ])

        def filter_bad_translations(t):
            """ Return True if translation is bad, otherwise return False
            """
            return (
                not t.value or
                not t.value.strip() or
                t.src == t.value or
                (getattr(t, 'source', None) and t.source == t.value)
            )

        bad_translations = trans.filtered(filter_bad_translations)

        rate_by_addon = {}
        for addon in addons:
            addon_data = rate_by_addon[addon] = {}

            addon_data['terms_total'] = trans_total = len(trans.filtered(
                lambda r: r.module == addon))
            addon_data['terms_untranslated'] = trans_fail = len(
                bad_translations.filtered(lambda r: r.module == addon))

            if trans_total:
                addon_data['rate'] = 1.0 - (float(trans_fail) /
                                            float(trans_total))
            else:
                addon_data['rate'] = 1.0

            addon_data['rate'] *= 100.0

        if trans:
            total_rate = 1.0 - float(len(bad_translations)) / float(len(trans))
        else:
            total_rate = 0.0

        total_rate *= 100.0
        return {
            'total_rate': total_rate,
            'terms_total': len(trans),
            'terms_untranslated': len(bad_translations),
            'by_addon': rate_by_addon,
        }

    def print_translation_rate(self, translation_rate, colored=False):
        """ Print translation rate computed by `compute_translation_rate`
        """
        if not translation_rate['by_addon']:
            print("No translation data.")
            return
        name_col_width = max([len(i) for i in translation_rate['by_addon']])

        header_format_str = "%%-%ds | %%10s | %%15s | %%+10s" % name_col_width
        row_format_str = "%%-%ds | %%10s | %%15s | %%7.2f" % name_col_width
        row_format_colored_str = (
            "%%-%ds | %%10s | %%15s | {color}%%7.2f{nocolor}" % name_col_width)
        spacer_str = "-" * (name_col_width + 3 + 10 + 3 + 15 + 3 + 10)

        def format_addon_rate(addon, rate_data, colored=colored):
            rate = rate_data['rate']
            format_str = row_format_str
            if colored and rate < 75.0:
                format_str = row_format_colored_str.format(
                    color=REDC, nocolor=NC)
            elif colored and rate < 90:
                format_str = row_format_colored_str.format(
                    color=YELLOWC, nocolor=NC)
            elif colored:
                format_str = row_format_colored_str.format(
                    color=GREENC, nocolor=NC)
            return format_str % (
                addon, rate_data['terms_total'],
                rate_data['terms_untranslated'],
                rate_data['rate'],
            )

        # Print header
        print(header_format_str % (
            'Addon', 'Total', 'Untranslated', 'Rate'))
        print(spacer_str)

        # Print translation rate by addon
        for addon, rate_data in translation_rate['by_addon'].items():
            print(format_addon_rate(addon, rate_data, colored=colored))

        # Print total translation rate
        print(spacer_str)
        print(
            row_format_str % (
                'TOTAL', translation_rate['terms_total'],
                translation_rate['terms_untranslated'],
                translation_rate['total_rate']))

    def assert_translation_rate(self, rate, min_total_rate=None,
                                min_addon_rate=None):
        """ Check translation rate, and return number, that can be used as exit
            code
        """
        if min_total_rate is not None and rate['total_rate'] < min_total_rate:
            return 1

        if min_addon_rate is not None:
            for addon, rate_data in rate['by_addon'].items():
                if rate_data['rate'] < min_addon_rate:
                    return 2
        return 0

    def check_translation_rate(self, lang, addons, min_total_rate=None,
                               min_addon_rate=None, colored=False):
        """ Check translation rate
        """
        trans_rate = self.compute_translation_rate(lang, addons)
        self.print_translation_rate(trans_rate, colored=colored)
        return self.assert_translation_rate(
            trans_rate,
            min_total_rate=min_total_rate,
            min_addon_rate=min_addon_rate)

    def generate_pot_file(self, module_name, remove_dates):
        """ Generate .pot file for a module
        """
        if not re.match(r'^[a-zA-Z0-9_]+$', module_name):
            raise ValueError("Invalid module name: %r" % module_name)
        try:
            module_path = self.odoo.modules.module.get_module_path(module_name)
            i18n_dir = os.path.join(module_path, 'i18n')
            if not os.path.exists(i18n_dir):
                os.mkdir(i18n_dir)
            pot_file = os.path.join(i18n_dir, '%s.pot' % module_name)

            with contextlib.closing(io.BytesIO()) as buf:
                # Compatibility between different versions:
                # - Odoo tools has import `from .translate import *`
                # - Some odoo versions has `translate` function in
                # `odoo.tools.translate` module, that shadows
                # `odoo.tools.translate` module
                #
                # Thus, at first, we try to import `trans_export` directly from
                # tools, if it is imported as wildcard.
                # And if it does not work, then we try to import it from
                # `translate` module
                try:
                    tr_export_fn = self.odoo.tools.trans_export
                except AttributeError:
                    tr_export_fn = self.odoo.tools.translate.trans_export

                if self.odoo.release.version_info >= (19,):
                    # trans_export() takes an Environment from 19.0 on,
                    # a cursor up to and including 18.0.
                    tr_export_fn(None, [module_name], buf, 'po', self.env)
                else:
                    tr_export_fn(None, [module_name], buf, 'po', self.cr)
                data = buf.getvalue().decode('utf-8')

            if remove_dates:
                data = re.sub(
                    r'"POT?-(Creation|Revision)-Date:.*?"[\n\r]',
                    '', data, flags=re.MULTILINE)

            with open(pot_file, 'wb') as pot_f:
                pot_f.write(data.encode('utf-8'))
        except Exception:
            _logger.error("Error", exc_info=True)
            raise

    def update_module_list(self):
        if self.odoo._api_v7:
            with self.cursor() as cr:
                return self.registry['ir.module.module'].update_list(cr, 1)

        updated, added = self['ir.module.module'].update_list()
        self.cr.commit()
        return updated, added

    def __getitem__(self, name):
        return self.env[name]


class LocalDBService(object):
    """ Representation of database service,
        That could be used to run database operations,
        like create database, drop database, etc
    """
    def __init__(self, client):
        self._client = client
        self._dispatch = None

    @property
    def odoo(self):
        """ Odoo module
        """
        return self._client.odoo

    @property
    def dispatch(self):
        if self._dispatch is None:
            if self.odoo._api_v7:
                self._dispatch = (
                    self.odoo.netsvc.ExportService.getService('db').dispatch)
            else:
                self._dispatch = functools.partial(
                    self.odoo.http.dispatch_rpc, 'db')
        return self._dispatch

    def cursor(self, dbname):
        """ Get cursor for specified database name.
        """
        registry = get_registry(dbname)
        if self.odoo._api_v7:
            class CursorWrapper:
                def __init__(self, cr):
                    self._cr = cr

                def __enter__(self):
                    return self._cr

                def __exit__(self, exc_type, exc_value, traceback):
                    if exc_type is None:
                        self._cr.commit()
                    self._cr.close()

                def __getattr__(self, name):
                    return getattr(self._cr, name)

            return CursorWrapper(registry.db.cursor())

        return registry.cursor()

    def create_database(self, *args, **kwargs):
        if self.odoo._api_v7:
            return self.odoo.netsvc.ExportService.getService('db').exp_create(
                *args, **kwargs)
        if self.odoo.release.version_info >= (20,):
            dbname, demo, lang = args
            # 20's create() is keyword-only and requires user_password;
            # default to 'admin', matching exp_create_database's old
            # default on 19 and below.
            user_password = kwargs.get('user_password') or 'admin'
            return self.odoo.modules.db.create(
                dbname, demo=demo, lang=lang, user_password=user_password,
                country_code=kwargs.get('country_code'))
        return self.odoo.service.db.exp_create_database(*args, **kwargs)

    def list_databases(self):
        if odoo.release.version_info < (9,):
            return self.list()
        if self.odoo.release.version_info >= (20,):
            return self.odoo.modules.db.list_dbs(force=True)
        return self.odoo.service.db.list_dbs(True)

    def is_initialized(self, dbname):
        with self.cursor(dbname) as cr:
            cr.execute("SET SESSION lock_timeout = '15s'")
            success = self.odoo.modules.db.is_initialized(cr)
        return success

    def initialize(self, dbname, demo, lang, **kwargs):
        user_password = kwargs.pop('user_password', None)
        if self.odoo.release.version_info >= (20,):
            # 20's _initialize_db() dropped the leading numeric
            # message/thread ID and is keyword-only.
            self.odoo.modules.db._initialize_db(
                dbname, demo=demo, lang=lang, user_password=user_password,
                **kwargs)
            return
        # The first argument to _initialize_db is a numeric message/thread ID.
        # In early Odoo versions (7.0), long-running database operations were
        # dispatched as threaded jobs and this ID was used to store and later
        # retrieve the result via the internal job-result registry.  When
        # calling the function directly (outside the RPC/dispatch layer) the
        # value is not used to look up any result, so any integer is valid.
        # We pass 1 as a conventional placeholder, matching the pattern used
        # in Odoo's own test helpers and direct internal call sites.
        self.odoo.service.db._initialize_db(
            1, dbname, demo, lang, user_password, **kwargs)

    def _restore_database_v7(self, db_name, file_path):
        """ Implement specific restore of database for Odoo 7.0
        """
        db_service = self.odoo.netsvc.ExportService.getService('db')
        with db_service._set_pg_password_in_environment():
            if db_service.exp_db_exist(db_name):
                _logger.warning('RESTORE DB: %s already exists', db_name)
                raise Exception("Database already exists")

            db_service._create_empty_database(db_name)

            cmd = ['pg_restore', '--no-owner']
            if self.odoo.tools.config['db_user']:
                cmd.append('--username=' + self.odoo.tools.config['db_user'])
            if self.odoo.tools.config['db_host']:
                cmd.append('--host=' + self.odoo.tools.config['db_host'])
            if self.odoo.tools.config['db_port']:
                cmd.append('--port=' + str(self.odoo.tools.config['db_port']))
            cmd.append('--dbname=' + db_name)
            cmd.append(file_path)
            args2 = tuple(cmd)

            stdin, stdout = self.odoo.tools.exec_pg_command_pipe(*args2)
            stdin.close()
            res = stdout.close()
            if res:
                raise Exception("Couldn't restore database")
            _logger.info('RESTORE DB: %s', db_name)

            return True

    def restore_database(self, db_name, dump_file):
        if self.odoo._api_v7:
            return self._restore_database_v7(db_name, dump_file)

        if self.odoo.release.version_info >= (20,):
            # 20's own restore() is zip-only: it unzips the dump
            # unconditionally (odoo-bin db load --help points non-zip
            # dumps at pg_restore instead). Decide the format BEFORE
            # creating anything: restore() creates the empty db before it
            # opens the file, so calling it on a non-zip dump raises
            # zipfile.BadZipFile and leaves an empty db behind.
            if zipfile.is_zipfile(dump_file):
                self.odoo.modules.db.restore(db_name, dump_file)
                return True

            # <= 7.0 / pg_restore custom-format dump: restore it the same
            # way 19.0's service.db.restore_db() else-branch did, except
            # that on failure we drop the database this call just created
            # instead of leaving it behind, as 19.0 used to.
            if self.odoo.modules.db.exist(db_name):
                _logger.warning('RESTORE DB: %s already exists', db_name)
                raise Exception("Database already exists")
            self.odoo.modules.db._create_empty_database(db_name)
            pg_restore = self.odoo.tools.misc.find_pg_tool('pg_restore')
            r = subprocess.run(
                [pg_restore, '--dbname=' + db_name, '--no-owner', dump_file],
                env=self.odoo.tools.misc.exec_pg_environ(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
            if r.returncode != 0:
                self.odoo.modules.db.drop(db_name)
                raise Exception("Couldn't restore database")
            self.odoo.modules.registry.Registry.new(db_name)
            return True

        self.odoo.service.db.restore_db(db_name, dump_file)
        return True

    def _backup_database_v7(self, db_name, file_path):
        """ Implement specific backup of database for Odoo 7.0
        """
        db_service = self.odoo.netsvc.ExportService.getService('db')
        with db_service._set_pg_password_in_environment():
            cmd = ['pg_dump', '--format=c', '--no-owner']
            if self.odoo.tools.config['db_user']:
                cmd.append('--username=' + self.odoo.tools.config['db_user'])
            if self.odoo.tools.config['db_host']:
                cmd.append('--host=' + self.odoo.tools.config['db_host'])
            if self.odoo.tools.config['db_port']:
                cmd.append('--port=' + str(self.odoo.tools.config['db_port']))
            cmd.append(db_name)

            stdin, stdout = self.odoo.tools.exec_pg_command_pipe(*tuple(cmd))
            stdin.close()
            with open(file_path, 'wb') as f:
                import shutil
                shutil.copyfileobj(stdout, f)
            res = stdout.close()

        if res:
            _logger.error(
                'DUMP DB: %s failed! Please verify the configuration of '
                'the database password on the server. '
                'You may need to create a .pgpass file for '
                'authentication, or specify `db_password` in the '
                'server configuration file.', db_name)
            raise Exception("Couldn't dump database")
        _logger.info('DUMP DB successful: %s', db_name)
        return True

    def backup_database(self, db_name, backup_format, file_path):
        if self.odoo._api_v7:
            if backup_format != 'sql':
                raise Exception("Odoo v7 does not support non-sql backups!")
            return self._backup_database_v7(db_name, file_path)

        if self.odoo.release.version_info >= (20,):
            # Keep the CLI contract: --format sql has always meant
            # "pg_dump --format=c, not zip". Pre-20 dump_db() only ever
            # checked for 'zip' and sent anything else down that path, but
            # 20's dump() validates the literal value and only accepts
            # 'zip' or 'dump' for that same path, so translate it here.
            if backup_format == 'sql':
                backup_format = 'dump'
            with open(file_path, 'wb') as f:
                self.odoo.modules.db.dump(
                    db_name, f, backup_format=backup_format)
            return True

        with open(file_path, 'wb') as f:
            self.odoo.service.db.dump_db(db_name, f, backup_format)
        return True

    def dump_db_manifest(self, dbname):
        """ Generate db manifest for backup

            :return str: JSON representation of manifest
        """

        with self.cursor(dbname) as cr:
            # Query the version string directly from PostgreSQL instead of
            # reading the psycopg2-internal server_version integer.  The
            # integer encoding changed at PG 10 (MAJOR*10000+MINOR*100+PATCH
            # before, MAJOR*10000+MINOR after), which made the old divmod
            # formula produce "14.0" instead of "14.5" for PG 10+.  Using
            # SHOW also avoids touching cr._obj, a psycopg2 internal that
            # does not exist in psycopg3.
            cr.execute("SHOW server_version")
            pg_version_full = cr.fetchone()[0]  # e.g. "14.5" or "9.6.23"
            pg_version = '.'.join(pg_version_full.split('.')[:2])
            cr.execute("""
                SELECT name, latest_version
                FROM ir_module_module
                WHERE state = 'installed'
            """)
            modules = dict(cr.fetchall())
            manifest = {
                'odoo_dump': '1',
                'db_name': cr.dbname,
                'version': self.odoo.release.version,
                'version_info': self.odoo.release.version_info,
                'major_version': self.odoo.release.major_version,
                'pg_version': pg_version,
                'modules': modules,
            }
        return json.dumps(manifest, indent=4)

    def drop(self, admin_passwd, dbname):
        if self.odoo.release.version_info >= (20,):
            # 20's drop() takes no admin password.
            self.odoo.modules.db.drop(dbname)
            return True
        return self.dispatch('drop', (admin_passwd, dbname))

    def rename(self, admin_passwd, oldname, newname):
        if self.odoo.release.version_info >= (20,):
            # 20's rename() takes no admin password.
            self.odoo.modules.db.rename(oldname, newname)
            return True
        return self.dispatch('rename', (admin_passwd, oldname, newname))

    def duplicate_database(self, admin_passwd, srcname, newname):
        if self.odoo.release.version_info >= (20,):
            # 20's duplicate() takes no admin password.
            self.odoo.modules.db.duplicate(srcname, newname)
            return True
        return self.dispatch(
            'duplicate_database', (admin_passwd, srcname, newname))

    def db_exist(self, dbname):
        if self.odoo.release.version_info >= (20,):
            return self.odoo.modules.db.exist(dbname)
        return self.dispatch('db_exist', (dbname,))

    def __getattr__(self, name):
        def db_service_method(*args):
            return self.dispatch(name, args)
        return db_service_method


class LOdoo(object):
    """ Wrapper for local odoo instance

        (Singleton)
    """
    __lodoo = None

    def __new__(cls, *args, **kwargs):
        if not cls.__lodoo:
            cls.__lodoo = super(LOdoo, cls).__new__(cls)
        return cls.__lodoo

    def __init__(self, conf_path=None):
        if hasattr(self, '_odoo'):
            return
        self._conf_path = conf_path
        self._odoo = None
        self._registries = {}
        self._db_service = None

    def start_odoo(self, options=None, no_http=False):
        """ Start the odoo services.
            Optionally provide extra options
        """
        if self._odoo:
            raise Exception("Odoo already started!")

        options = options[:] if options is not None else []

        if not any(
                o.startswith('--conf') or o.startswith('-c') for o in options):
            if self._conf_path:
                options += ["--conf=%s" % self._conf_path]

        # Set workers = 0 if other not specified
        if not any(o.startswith('--workers') for o in options):
            options.append('--workers=0')

        if no_http and odoo.release.version_info < (11,):
            options.append('--no-xmlrpc')
        elif no_http:
            options.append('--no-http')

        odoo.tools.config.parse_config(options)
        if odoo.tools.config.get('sentry_enabled', False):
            odoo.tools.config['sentry_enabled'] = False

        if (8,) <= odoo.release.version_info < (15,):
            if not hasattr(odoo.api.Environment._local, 'environments'):
                odoo.api.Environment._local.environments = (
                    odoo.api.Environments())

        if odoo.release.version_info < (8,):
            odoo.service.start_internal()
        else:
            # Load server-wide modules
            odoo.service.server.load_server_wide_modules()

        # Save odoo var on object level
        self._odoo = odoo

    @property
    def odoo(self):
        """ Return initialized Odoo package
        """
        if self._odoo is None:
            raise Exception(
                "Odoo is not started. please call 'start_odoo' method first.")
        return self._odoo

    @property
    def db(self):
        """ Return database management service
        """
        if self._db_service is None:
            self._db_service = LocalDBService(self)
        return self._db_service

    def get_registry(self, dbname):
        registry = self._registries.get(dbname, None)
        if registry is None:
            registry = self._registries[dbname] = LocalRegistry(self, dbname)
        return registry

    def __getitem__(self, name):
        return self.get_registry(name)


@atexit.register
def cleanup():
    """ Do clean up and close database connections on exit
    """
    if odoo.release.version_info < (10,):
        dbnames = odoo.modules.registry.RegistryManager.registries.keys()
    elif (
        odoo.release.version_info < (13,) or odoo.release.version_info > (18,)
    ):
        dbnames = odoo.modules.registry.Registry.registries.keys()
    else:
        dbnames = odoo.modules.registry.Registry.registries.d.keys()

    for db in dbnames:
        odoo.sql_db.close_db(db)


# Command Line Interface
@click.group()
@click.option('--conf', type=click.Path(exists=True), default=None)
@click.pass_context
def cli(ctx, conf):
    ctx.obj = LOdoo(conf)


@cli.command('db-list')
@click.pass_context
def db_list_databases(ctx):
    ctx.obj.start_odoo(['--logfile=/dev/null'])
    dbs = ctx.obj.db.list_databases()
    if dbs:
        click.echo('\n'.join(['%s' % d for d in dbs]))


@cli.command('db-create')
@click.argument('dbname', required=True)
@click.option('--demo/--no-demo', type=bool, default=False)
@click.option('--lang', default='en_US')
@click.option('--password', default=None)
@click.option('--country', default=None)
@click.pass_context
def db_create_database(ctx, dbname, demo, lang, password, country):
    ctx.obj.start_odoo()
    kwargs = {}
    if password:
        kwargs['user_password'] = password
    if country and ctx.obj.odoo.release.version_info > (8,):
        kwargs['country_code'] = country
    ctx.obj.db.create_database(dbname, demo, lang, **kwargs)


@cli.command('db-exists')
@click.argument('dbname')
@click.pass_context
def db_exists_database(ctx, dbname):
    ctx.obj.start_odoo(['--logfile=/dev/null'])
    success = ctx.obj.db.db_exist(dbname)
    if not success:
        ctx.exit(1)


@cli.command('db-is-initialized')
@click.argument('dbname')
@click.pass_context
def db_is_initialized_database(ctx, dbname):
    ctx.obj.start_odoo(['--logfile=/dev/null'])
    success = ctx.obj.db.is_initialized(dbname)
    if not success:
        ctx.exit(1)


@cli.command('db-initialize')
@click.argument('dbname', required=True)
@click.option('--demo/--no-demo', type=bool, default=False)
@click.option('--lang', default='en_US')
@click.option('--password', default='admin')
@click.option('--country', default=None)
@click.pass_context
def db_initialize_database(ctx, dbname, demo, lang, password, country):
    ctx.obj.start_odoo(['--logfile=/dev/null'])
    success = ctx.obj.db.is_initialized(dbname)
    if success:
        _logger.warning('Initialize DB: %s has already initialized', dbname)
        ctx.exit(1)
    kwargs = {}
    if password:
        kwargs['user_password'] = password
    if country and ctx.obj.odoo.release.version_info > (8,):
        kwargs['country_code'] = country
    ctx.obj.db.initialize(dbname, demo, lang, **kwargs)


@cli.command('db-drop')
@click.argument('dbname')
@click.pass_context
def db_drop_database(ctx, dbname):
    ctx.obj.start_odoo()

    # TODO: Find a way to avoid reading it from config
    success = ctx.obj.db.drop(
        ctx.obj.odoo.tools.config['admin_passwd'], dbname)
    if not success:
        ctx.exit(1)
        raise click.ClickException("Cannot drop database %s" % dbname)


@cli.command('db-rename')
@click.argument('oldname')
@click.argument('newname')
@click.pass_context
def db_rename_database(ctx, oldname, newname):
    ctx.obj.start_odoo()

    ctx.obj.db.rename(
        ctx.obj.odoo.tools.config['admin_passwd'], oldname, newname)


@cli.command('db-copy')
@click.argument('srcname')
@click.argument('newname')
@click.pass_context
def db_copy_database(ctx, srcname, newname):
    ctx.obj.start_odoo()

    ctx.obj.db.duplicate_database(
        ctx.obj.odoo.tools.config['admin_passwd'], srcname, newname)


@cli.command('db-backup')
@click.argument('dbname')
@click.argument('dumpfile', type=click.Path(exists=False))
@click.option(
    '--format', '-f', '_format',
    type=click.Choice(['zip', 'sql']),
    default='zip')
@click.pass_context
def db_backup_database(ctx, dbname, dumpfile, _format):
    ctx.obj.start_odoo()
    ctx.obj.db.backup_database(dbname, _format, dumpfile)


@cli.command('db-restore')
@click.argument('dbname')
@click.argument('backup', type=click.Path(exists=True))
@click.pass_context
def db_restore_database(ctx, dbname, backup):
    ctx.obj.start_odoo()

    success = ctx.obj.db.restore_database(dbname, backup)
    if not success:
        ctx.exit(1)


@cli.command('db-dump-manifest')
@click.argument('dbname')
@click.pass_context
def db_dump_database_manifest(ctx, dbname):
    ctx.obj.start_odoo()
    click.echo(ctx.obj.db.dump_db_manifest(dbname))


@cli.command('addons-uninstall')
@click.argument('dbname')
@click.argument('addons')
@click.pass_context
def addons_uninstall_addons(ctx, dbname, addons):
    ctx.obj.start_odoo(
        ['--stop-after-init', '--max-cron-threads=0', '--pidfile=/dev/null'],
        no_http=True)

    db = ctx.obj[dbname]
    modules = db['ir.module.module'].search([
        ('name', 'in', addons.split(',')),
        ('state', 'in', ('installed', 'to upgrade', 'to remove')),
    ])
    if odoo.release.version_info >= (19,):
        # Odoo 19+ refuses a module operation while any module is in a
        # pending state, the modules to uninstall included. A module that
        # is being uninstalled has nothing left to upgrade.
        modules.filtered(lambda m: m.state == 'to upgrade').write(
            {'state': 'installed'})
    modules.button_immediate_uninstall()
    click.echo(", ".join(modules.mapped('name')))


@cli.command('addons-update-list')
@click.argument('dbname')
@click.pass_context
def addons_update_module_list(ctx, dbname):
    ctx.obj.start_odoo(
        ['--stop-after-init', '--max-cron-threads=0', '--pidfile=/dev/null'],
        no_http=True,
    )

    db = ctx.obj[dbname]
    updated, added = db.update_module_list()
    click.echo("updated: %d\nadded: %d\n" % (updated, added))


@cli.command('tr-generate-pot-file')
@click.argument('dbname')
@click.argument('addon')
@click.option('--remove-dates/--no-remove-dates', type=bool, default=False)
@click.pass_context
def translations_generate_pot_file(ctx, dbname, addon, remove_dates):
    ctx.obj.start_odoo()
    ctx.obj[dbname].generate_pot_file(addon, remove_dates)


@cli.command('tr-check-translation-rate')
@click.argument('dbname', type=str)
@click.argument('addons', type=str)
@click.option('--lang', '-l', type=str, required=True)
@click.option('--min-total-rate', type=int, default=None)
@click.option('--min-addon-rate', type=int, default=None)
@click.option('--colors/--no-colors', type=bool, default=False)
@click.pass_context
def translations_check_translations_rate(ctx, dbname, addons, lang,
                                         min_total_rate, min_addon_rate,
                                         colors):
    ctx.obj.start_odoo()
    res = ctx.obj[dbname].check_translation_rate(
        lang, addons.split(','),
        min_total_rate=min_total_rate,
        min_addon_rate=min_addon_rate,
        colored=colors,
    )
    ctx.exit(res)


@cli.command('odoo-recompute')
@click.argument('dbname')
@click.argument('model')
@click.option('--parent-store', type=bool, is_flag=True, default=False)
@click.option('--field', '-f', 'fields', multiple=True, default=[])
@click.pass_context
def odoo_recompute_fields(ctx, dbname, model, parent_store, fields):
    ctx.obj.start_odoo()

    if parent_store:
        ctx.obj[dbname].recompute_parent_store(model)
    else:
        ctx.obj[dbname].recompute_fields(model, fields)


@cli.command('run-py-script')
@click.argument('dbname')
@click.argument(
    'script-path',
    type=click.Path(
        exists=True, dir_okay=False, file_okay=True, resolve_path=True))
@click.pass_context
def odoo_run_python_script(ctx, dbname, script_path):
    ctx.obj.start_odoo(
        ['--stop-after-init', '--max-cron-threads=0', '--pidfile=/dev/null'],
        no_http=True)

    script_globals = {
        '__builtins__': __builtins__,
        'env': ctx.obj[dbname].env,
        'cr': ctx.obj[dbname].cr,
        'registry': ctx.obj[dbname].registry,
        'odoo': ctx.obj.odoo,
    }

    if sys.version_info.major < 3:
        execfile(script_path, script_globals)  # noqa
    else:
        with open(script_path, "rt") as script_file:
            exec(script_file.read(), script_globals)


if __name__ == '__main__':
    cli()
