import logging
import os

import random
import string
import boto3
from hashlib import sha1
import mysql.connector
from botocore.exceptions import ClientError
from cfn_resource_provider import ResourceProvider

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

request_schema = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "type": "object",
    "oneOf": [
        {"required": ["Database", "User", "PasswordParameterName"]},
        {"required": ["Database", "User", "UseIamAuth"]},
        {"required": ["Database", "User", "PasswordPCOConfig"]}
    ],
    "properties": {
        "Database": {"$ref": "#/definitions/connection"},
        "User": {
            "type": "string",
            "maxLength": 32,
            "description": "the user to create"
        },
        "PasswordParameterName": {
            "type": "string",
            "minLength": 1,
            "description": "the name of the password in the Parameter Store."
        },
        "PasswordPCOConfig": {
            "type": "object",
            "description": "a SECRET in PCO Config that must already exist; it is read, never written",
            "required": ["RoleArn", "TableName", "Namespace", "Name"],
            "properties": {
                "RoleArn": {"type": "string", "description": "the config store's read-only role"},
                "TableName": {"type": "string"},
                "Namespace": {"type": "string"},
                "Name": {"type": "string"}
            }
        },
        "UseIamAuth": {
            "type": "boolean",
            "description": "Use IAM auth instead of a password"
        },
        "GlobalUserPermisions": {
            "type": "array",
            "items": {
                "type": "string"
            }
        },
        "UserPermissions": {
            "type": "array",
            "items": {
                "type": "string"
            }
        },
        "WithDatabase": {
            "type": "boolean",
            "default": "True",
            "description": "create a database with the same name, or only a user"
        },
        "DeletionPolicy": {
            "type": "string",
            "default": "Retain",
            "enum": ["Drop", "Retain"]
        }
    },
    "definitions": {
        "connection": {
            "type": "object",
            "oneOf": [
                {"required": ["DBName", "Host", "Port", "User", "PasswordParameterName"]}
            ],
            "properties": {
                "DBName": {
                    "type": "string",
                    "default": "mysql",
                    "description": "the name of the database"
                },
                "Host": {
                    "type": "string",
                    "description": "the host of the database"
                },
                "Port": {
                    "type": "integer",
                    "default": 3306,
                    "description": "the network port of the database"
                },
                "User": {
                    "type": "string",
                    "maxLength": 32,
                    "description": "the username of the database owner"
                },
                "PasswordParameterName": {
                    "type": "string",
                    "description": "the name of the database owner password in the Parameter Store."
                }
            }
        }
    }
}


def mysql_password(passwd):
    """
    Hash string twice with SHA1 and return uppercase hex digest,
    prepended with an asterix.

    This function is identical to the MySQL PASSWORD() function.
    """
    pass1 = sha1(passwd.encode('utf-8')).digest()
    pass2 = sha1(pass1).hexdigest()
    return "*" + pass2.upper()

def generate_password():
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=16))


class MySQLUser(ResourceProvider):

    def __init__(self):
        super(MySQLUser, self).__init__()
        self.ssm = boto3.client('ssm')
        self.connection = None
        self.request_schema = request_schema

    def convert_property_types(self):
        self.heuristic_convert_property_types(self.properties)

    def get_password(self, name):
        try:
            log.info("Getting password from SSM using key: %s", name)
            response = self.ssm.get_parameter(Name=name, WithDecryption=True)
            if response['Parameter']['Value']:
                return response['Parameter']['Value']
            else:
                log.info("No password found")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'ParameterNotFound':
                return None
            raise ValueError('Could not obtain password using name {}, {}'.format(name, e))

    def set_password(self, name):
        try:
            log.info("Setting password for new user in parameter store key: %s", name)
            response = self.ssm.put_parameter(
                Name=name, 
                Description='MySQL Password', 
                Overwrite=True,
                Value=generate_password(), 
                Type='SecureString')
        except ClientError as e:
            raise ValueError('Could not set password using name {}, {}'.format(name, e))

    def config_table(self, role_arn):
        credentials = boto3.client('sts').assume_role(
            RoleArn=role_arn, RoleSessionName='mysql-user-provider')['Credentials']
        return boto3.client(
            'dynamodb', region_name='us-east-1',
            aws_access_key_id=credentials['AccessKeyId'],
            aws_secret_access_key=credentials['SecretAccessKey'],
            aws_session_token=credentials['SessionToken'])

    def get_config_password(self, config):
        # PCO Config only lets people create values, so this never writes one.
        name = '%s.%s' % (config['Namespace'], config['Name'])
        # The read role can reach every SECRET; only database passwords may be sent to a MySQL host.
        if config['Name'] != 'database/password' and not config['Name'].endswith('/database/password'):
            raise ValueError('PasswordPCOConfig can only read a database password (a name ending in database/password), '
                             'not {}'.format(name))
        log.info("Getting password from PCO Config: %s", name)
        try:
            item = self.config_table(config['RoleArn']).get_item(
                TableName=config['TableName'],
                Key={'PK': {'S': 'P#' + config['Namespace']},
                     'SK': {'S': 'LATEST#GLOBAL#' + config['Name']}}).get('Item')
        except ClientError as e:
            raise ValueError('Could not read {} from PCO Config, {}'.format(name, e))
        # Promoting a SECRET between stores leaves this placeholder until someone fills it in.
        value = item.get('Value', {}).get('S') if item and 'DeletedAt' not in item else None
        if not value or value == 'PROMOTED UPDATE ME':
            raise ValueError('No password found in PCO Config for {}; create it there first'.format(name))
        return value

    @property
    def user_password(self):
        if self.get('PasswordPCOConfig'):
            return self.get_config_password(self.get('PasswordPCOConfig'))
        # Use the existing password, so a password set with `pco env` or shared with other
        # clusters is never overwritten. Generate one only when the parameter is missing.
        name = self.get('PasswordParameterName')
        password = self.get_password(name)
        if password is None:
            self.set_password(name)
            password = self.get_password(name)
        return password

    @property
    def dbowner_password(self):
        db = self.get('Database')
        password = self.get_password(db['PasswordParameterName'])
        if password is None:
            raise ValueError('No password found in parameter {}'.format(db['PasswordParameterName']))
        return password

    @property
    def user(self):
        return self.get('User')

    @property
    def use_iam_auth(self):
        return self.get("UseIamAuth", False)

    @property
    def global_user_permissions(self):
        return ", ".join(self.get("GlobalUserPermissions", []))
    
    @property
    def user_permissions(self):
        return ", ".join(self.get("UserPermissions", []))

    @property
    def mysql_user(self):
        return self.user.split('@')[0]

    @property
    def mysql_user_host(self):
        parts = self.user.split('@')
        return parts[1] if len(parts) > 1 else '%'

    @property
    def host(self):
        return self.get('Database', {}).get('Host', None)

    @property
    def port(self):
        return self.get('Database', {}).get('Port', 3306)

    @property
    def dbname(self):
        return self.get('Database', {}).get('DBName', 'mysql')

    @property
    def dbowner(self):
        return self.get('Database', {}).get('User', None)

    @property
    def with_database(self):
        return self.get('WithDatabase', False)

    @property
    def deletion_policy(self):
        return self.get('DeletionPolicy')

    @property
    def connect_info(self):
        return {'host': self.host, 'port': self.port, 'database': self.dbname,
                'user': self.dbowner, 'password': self.dbowner_password, 'connection_timeout': 10}

    @property
    def allow_update(self):
        return self.url == self.physical_resource_id

    @property
    def url(self):
        if self.with_database:
            return 'mysql:%s:%s:%s:%s:%s' % (self.host, self.port, self.dbname, self.mysql_user, self.user)
        else:
            return 'mysql:%s:%s:%s::%s' % (self.host, self.port, self.dbname, self.user)

    def connect(self):
        log.info('connecting to database %s on port %d as user %s', self.host, self.port, self.dbowner)
        try:
            self.connection = mysql.connector.connect(**self.connect_info)
            log.info("Connected")
        except Exception as e:
            log.info("Connection failed: %s", e)
            raise ValueError('Failed to connect, %s' % e)

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def db_exists(self):
        cursor = self.connection.cursor()
        try:
            cursor.execute(
                "SELECT SCHEMA_NAME FROM information_schema.schemata WHERE SCHEMA_NAME = %s", [self.mysql_user])
            rows = cursor.fetchall()
            return len(rows) > 0
        finally:
            cursor.close()

    def user_exists(self):
        cursor = self.connection.cursor()
        try:
            cursor.execute(
                "SELECT * FROM mysql.user WHERE user = %s AND host = %s", [self.mysql_user, self.mysql_user_host])
            rows = cursor.fetchall()
            return len(rows) > 0
        finally:
            cursor.close()

    def drop_user(self):
        cursor = self.connection.cursor()
        try:
            if self.deletion_policy == 'Drop':
                log.info('drop user %s', self.user)
                cursor.execute('DROP USER %s', [self.user])
            else:
                if self.is_5_7_or_higher():
                    log.info('disable login of %s', self.user)
                    cursor.execute("ALTER USER %s@%s ACCOUNT LOCK", [self.mysql_user, self.mysql_user_host])
                else:
                    log.info('set random password for %s to disable login', self.user)
                    cursor.execute("SET PASSWORD FOR %s = %s", [
                        self.user,
                        mysql_password(''.join(random.choices(string.ascii_uppercase + string.digits, k=16)))])
        finally:
            cursor.close()

    def drop_database(self):
        if self.deletion_policy == 'Drop':
            log.info('drop database of %s', self.user)
            cursor = self.connection.cursor()
            try:
                cursor.execute('DROP DATABASE %s' % self.mysql_user)
            finally:
                cursor.close()
        else:
            log.info('not dropping database %s', self.mysql_user)

    def is_5_7_or_higher(self):
        cursor = self.connection.cursor()
        try:
            cursor.execute('select version()')
            version = cursor.fetchone()[0].split('.')
            return int(version[0]) > 5 or (int(version[0]) == 5 and int(version[1]) >= 7)
        except Exception as e:
            self.fail('failed to determine database version, {}'.format(e))
            raise e
        finally:
            cursor.close()

    def update_password(self):
        log.info('update password of user %s', self.user)
        cursor = self.connection.cursor()
        try:
            if self.is_5_7_or_higher():
                if self.use_iam_auth:
                    cursor.execute("ALTER USER %s@%s IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS' ACCOUNT UNLOCK", [
                        self.mysql_user, self.mysql_user_host])
                else:
                    cursor.execute("ALTER USER %s@%s IDENTIFIED BY %s ACCOUNT UNLOCK", [
                        self.mysql_user, self.mysql_user_host, self.user_password])
            else:
                cursor.execute("SET PASSWORD FOR %s = %s", [
                    self.user, self.user_password])
        finally:
            cursor.close()

    def do_create_user(self):
        log.info('create user %s', self.user)

        cursor = self.connection.cursor()
        try:
            if self.use_iam_auth:
                log.info("Create with IAM Auth")
                cursor.execute("CREATE USER %s@%s IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS'", [
                    self.mysql_user, self.mysql_user_host])
            else:
                log.info("Create with password")
                cursor.execute('CREATE USER %s@%s IDENTIFIED BY %s', [
                    self.mysql_user, self.mysql_user_host, self.user_password])
        finally:
            cursor.close()

    def grant_permissions(self):
        cursor = self.connection.cursor()
        try:
            if self.user_permissions:
                grant_query = f"""GRANT {self.user_permissions} ON `{self.dbname}`.* TO '{self.mysql_user}'@'{self.mysql_user_host}'"""
                log.info("Grant Query: %s", grant_query)
                cursor.execute(grant_query)
                log.info("local permissions granted")
            if self.global_user_permissions:
                grant_query = f"""GRANT {self.global_user_permissions} ON *.* TO '{self.mysql_user}'@'{self.mysql_user_host}'"""
                log.info("Grant Query: %s", grant_query)
                cursor.execute(grant_query)
                log.info("global permissions granted")
        finally:
            cursor.close()

    def create_database(self):
        log.info('create database %s', self.user)
        cursor = self.connection.cursor()
        try:
            cursor.execute("CREATE DATABASE %s" % self.mysql_user)
        finally:
            cursor.close()

    def grant_ownership(self):
        log.info('grant ownership on %s to %s', self.user, self.user)
        cursor = self.connection.cursor()
        try:
            cursor.execute("GRANT ALL ON %s.* TO '%s'@'%s' WITH GRANT OPTION" %
                           (self.mysql_user, self.mysql_user, self.mysql_user_host))
        finally:
            cursor.close()

    def drop(self):
        if self.with_database and self.db_exists():
            self.drop_database()
        if self.user_exists():
            self.drop_user()

    def create_user(self):
        if self.user_exists():
            self.update_password()
            self.grant_permissions()
        else:
            self.do_create_user()
            self.grant_permissions()

        if self.with_database:
            if self.db_exists():
                self.grant_ownership()
            else:
                self.create_database()
                self.grant_ownership()

    def create(self):
        try:
            self.connect()
            self.create_user()
            self.physical_resource_id = self.url
        except Exception as e:
            self.physical_resource_id = 'could-not-create'
            self.fail('Failed to create user, %s' % e)
        finally:
            self.close()

    def update(self):
        try:
            self.connect()
            if self.allow_update:
                self.update_password()
                self.grant_permissions()
            else:
                self.fail('Only the password of %s can be updated' % self.user)
        except Exception as e:
            self.fail('Failed to update the user, %s' % e)
        finally:
            self.close()

    def delete(self):
        if self.physical_resource_id == 'could-not-create':
            self.success('user was never created')
            return

        try:
            self.connect()
            self.drop()
        except Exception as e:
            return self.fail(str(e))
        finally:
            self.close()


database_request_schema = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "type": "object",
    "required": ["Database", "DatabaseName"],
    "properties": {
        # the same connection as Custom::MySQLUser, but DBName is only used to connect
        "Database": {
            "type": "object",
            "required": ["Host", "Port", "User", "PasswordParameterName"],
            "properties": request_schema["definitions"]["connection"]["properties"]
        },
        # Interpolated into CREATE DATABASE, which can't take bind parameters.
        "DatabaseName": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_-]{1,64}$",
            "description": "the database (schema) to create"
        },
        "CharacterSet": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_]+$",
            "default": "utf8mb4"
        },
        "Collation": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_]+$"
        }
    }
}


class MySQLDatabase(MySQLUser):
    """
    Creates a database (schema) if it does not exist, reusing MySQLUser's connection
    handling. It never drops one: deleting the resource, or renaming it, leaves the
    database and its data in place.
    """

    def __init__(self):
        super(MySQLDatabase, self).__init__()
        self.request_schema = database_request_schema

    @property
    def database_name(self):
        return self.get('DatabaseName')

    @property
    def url(self):
        return 'mysql-database:%s:%s:%s' % (self.host, self.port, self.database_name)

    def create_database(self):
        statement = 'CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET %s' % (
            self.database_name, self.get('CharacterSet'))
        if self.get('Collation'):
            statement += ' COLLATE %s' % self.get('Collation')
        log.info('%s', statement)
        cursor = self.connection.cursor()
        try:
            cursor.execute(statement)
        finally:
            cursor.close()

    def create(self):
        try:
            self.connect()
            self.create_database()
            self.physical_resource_id = self.url
        except Exception as e:
            self.physical_resource_id = 'could-not-create'
            self.fail('Failed to create database, %s' % e)
        finally:
            self.close()

    def update(self):
        # A new name or host gets a new physical id, so CloudFormation follows up with a
        # Delete of the old one, which leaves it in place. An existing database's character
        # set is never changed.
        try:
            self.connect()
            self.create_database()
            self.physical_resource_id = self.url
        except Exception as e:
            self.fail('Failed to update database, %s' % e)
        finally:
            self.close()

    def delete(self):
        self.success('databases are never dropped by this provider; %s left in place' % self.physical_resource_id)


grant_request_schema = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "type": "object",
    "required": ["Database", "User", "Privileges", "Object"],
    "properties": {
        "Database": database_request_schema["properties"]["Database"],
        # These three are interpolated into GRANT, so they are held to plain names.
        "User": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_.-]{1,32}(@[A-Za-z0-9_.%-]{1,255})?$",
            "description": "an existing user, as name or name@host (host defaults to %)"
        },
        "Privileges": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "pattern": r"^[A-Z_]+( [A-Z_]+)*$"},
            "description": "privileges to grant, e.g. SELECT or REPLICATION CLIENT"
        },
        # Not "On": YAML 1.1 reads an On key as the boolean true.
        "Object": {
            "type": "string",
            "pattern": r"^(\*\.\*|[A-Za-z0-9_$-]{1,64}\.(\*|[A-Za-z0-9_$-]{1,64}))$",
            "description": "what to grant on: *.*, database.* or database.table"
        }
    }
}


class MySQLGrant(MySQLUser):
    """
    Grants privileges on one object to a user that already exists, such as a user
    that was created by hand. It never creates the user or touches its password,
    and fails if the user isn't there.

    Grants are only ever added. Removing a privilege from the list, or deleting the
    resource, leaves what was granted in place: revoking on delete would undo the
    grant whenever a resource is renamed, because CloudFormation creates the new
    resource before it deletes the old one.
    """

    def __init__(self):
        super(MySQLGrant, self).__init__()
        self.request_schema = grant_request_schema

    @property
    def privileges(self):
        return ', '.join(self.get('Privileges'))

    @property
    def grant_object(self):
        database, table = self.get('Object').split('.')
        quote = lambda name: name if name == '*' else '`%s`' % name
        return '%s.%s' % (quote(database), quote(table))

    @property
    def url(self):
        return 'mysql-grant:%s:%s:%s@%s:%s' % (
            self.host, self.port, self.mysql_user, self.mysql_user_host, self.get('Object'))

    def grant(self):
        if not self.user_exists():
            raise ValueError("user '%s'@'%s' does not exist; this resource only grants to existing users" % (
                self.mysql_user, self.mysql_user_host))
        statement = 'GRANT %s ON %s TO %%s@%%s' % (self.privileges, self.grant_object)
        log.info('%s (user %s@%s)', statement, self.mysql_user, self.mysql_user_host)
        cursor = self.connection.cursor()
        try:
            cursor.execute(statement, [self.mysql_user, self.mysql_user_host])
        finally:
            cursor.close()

    def create(self):
        try:
            self.connect()
            self.grant()
            self.physical_resource_id = self.url
        except Exception as e:
            self.physical_resource_id = 'could-not-create'
            self.fail('Failed to grant, %s' % e)
        finally:
            self.close()

    def update(self):
        # A new user, host or object gets a new physical id, so CloudFormation follows up
        # with a Delete of the old one, which leaves the old grant in place.
        try:
            self.connect()
            self.grant()
            self.physical_resource_id = self.url
        except Exception as e:
            self.fail('Failed to update grant, %s' % e)
        finally:
            self.close()

    def delete(self):
        self.success('grants are never revoked by this provider; %s left in place' % self.physical_resource_id)


explain_procedure_request_schema = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "type": "object",
    "required": ["Database", "Schema", "User"],
    "properties": {
        "Database": database_request_schema["properties"]["Database"],
        # Interpolated into CREATE DATABASE, CREATE PROCEDURE and GRANT, so held to plain names.
        "Schema": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_$-]{1,64}$",
            "description": "the schema to create explain_statement in"
        },
        "CreateSchema": {
            "type": "boolean",
            "default": False,
            "description": "create the schema if it doesn't exist, for Datadog's own `datadog` schema; "
                           "leave it off for an app's schema, so a misspelled name fails"
        },
        "User": grant_request_schema["properties"]["User"]
    }
}

# Datadog Database Monitoring's explain procedure, as its MySQL setup docs give it.
# The agent switches to a query's schema (USE needs a privilege in that schema,
# which EXECUTE on this procedure gives) and calls it there. SQL SECURITY DEFINER
# runs the EXPLAIN as the procedure's creator, so the agent's user never needs
# SELECT on the app's tables.
EXPLAIN_PROCEDURE_BODY = """(IN query TEXT)
    SQL SECURITY DEFINER
BEGIN
    SET @explain := CONCAT('EXPLAIN FORMAT=json ', query);
    PREPARE stmt FROM @explain;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
END"""


class MySQLExplainProcedure(MySQLUser):
    """
    Creates Datadog's explain_statement procedure in one schema, if it isn't there,
    and grants EXECUTE on it to a user that already exists. It is created as the
    connecting (admin) user, who becomes its definer. With CreateSchema it also
    creates the schema, for the shared `datadog` schema the agent falls back to for
    queries with no default schema.

    Like MySQLGrant, it only ever adds: an existing procedure is left as it is, and
    deleting the resource leaves the procedure and the grant in place.
    """

    def __init__(self):
        super(MySQLExplainProcedure, self).__init__()
        self.request_schema = explain_procedure_request_schema

    @property
    def schema(self):
        return self.get('Schema')

    @property
    def create_schema(self):
        return self.get('CreateSchema', False)

    @property
    def url(self):
        return 'mysql-explain-procedure:%s:%s:%s:%s@%s' % (
            self.host, self.port, self.schema, self.mysql_user, self.mysql_user_host)

    def schema_exists(self):
        cursor = self.connection.cursor()
        try:
            cursor.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", [self.schema])
            return len(cursor.fetchall()) > 0
        finally:
            cursor.close()

    def create_procedure(self):
        if self.create_schema and not self.schema_exists():
            cursor = self.connection.cursor()
            try:
                log.info('CREATE DATABASE IF NOT EXISTS `%s`', self.schema)
                cursor.execute('CREATE DATABASE IF NOT EXISTS `%s`' % self.schema)
            finally:
                cursor.close()
        if not self.schema_exists():
            raise ValueError("schema '%s' does not exist" % self.schema)
        if not self.user_exists():
            raise ValueError("user '%s'@'%s' does not exist; this resource only grants to existing users" % (
                self.mysql_user, self.mysql_user_host))
        procedure = '`%s`.`explain_statement`' % self.schema
        cursor = self.connection.cursor()
        try:
            log.info('CREATE PROCEDURE IF NOT EXISTS %s', procedure)
            cursor.execute('CREATE PROCEDURE IF NOT EXISTS %s%s' % (procedure, EXPLAIN_PROCEDURE_BODY))
            log.info('GRANT EXECUTE ON PROCEDURE %s TO %s@%s', procedure, self.mysql_user, self.mysql_user_host)
            cursor.execute('GRANT EXECUTE ON PROCEDURE %s TO %%s@%%s' % procedure,
                           [self.mysql_user, self.mysql_user_host])
        finally:
            cursor.close()

    def create(self):
        try:
            self.connect()
            self.create_procedure()
            self.physical_resource_id = self.url
        except Exception as e:
            self.physical_resource_id = 'could-not-create'
            self.fail('Failed to create explain procedure, %s' % e)
        finally:
            self.close()

    def update(self):
        # A new schema, user or host gets a new physical id, so CloudFormation follows up
        # with a Delete of the old one, which leaves it in place.
        try:
            self.connect()
            self.create_procedure()
            self.physical_resource_id = self.url
        except Exception as e:
            self.fail('Failed to update explain procedure, %s' % e)
        finally:
            self.close()

    def delete(self):
        self.success('explain procedures are never dropped by this provider; %s left in place'
                     % self.physical_resource_id)


provider = MySQLUser()
database_provider = MySQLDatabase()
grant_provider = MySQLGrant()
explain_procedure_provider = MySQLExplainProcedure()


def handler(request, context):
    log.info("Request received: %s", request)
    if request.get('ResourceType') == 'Custom::MySQLDatabase':
        return database_provider.handle(request, context)
    if request.get('ResourceType') == 'Custom::MySQLGrant':
        return grant_provider.handle(request, context)
    if request.get('ResourceType') == 'Custom::MySQLExplainProcedure':
        return explain_procedure_provider.handle(request, context)
    return provider.handle(request, context)
    

