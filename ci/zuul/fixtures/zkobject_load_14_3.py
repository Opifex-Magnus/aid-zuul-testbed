# Copyright 2021-2022 Acme Gating, LLC
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

# Unmodified Zuul 14.3.0 ZKObject._loadData.
# https://opendev.org/zuul/zuul/src/tag/14.3.0/zuul/zk/zkobject.py
class ZKObject:
    @classmethod
    def _loadData(cls, context, path):
        if context.sessionIsInvalid():
            raise Exception("ZooKeeper session or lock not valid")
        try:
            io_factory = cls._getIOReadStreamFactory(context, path)
            compressed_data, zstat = cls._retry(context, cls._retryableLoad,
                                                context, io_factory)
            context.profileEvent('get', path)
        except Exception as exc:
            if cls.log_error_missing or not isinstance(exc, NoNodeError):
                context.log.error(
                    "Exception loading ZKObject at %s", path)
            if cls.delete_on_error:
                cls._delete(context, path)
            raise
        return compressed_data, zstat
