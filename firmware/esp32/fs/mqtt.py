"""
Control the player using MQTT, with Home Assistant discovery.

Topics: greatcircles/<id>/<path>/{state,set}, where path is one of: light,
animation, previous, next, gamma, or ani/<animation>/<setting>

No TLS: usocket releases the GIL while waiting, but ussl's handshake does
not, which would stall the animation.
"""

import _thread, math, ujson, utime

from umqtt.simple import MQTTClient

import config, wifi
from configform import Slider, Color, MultipleChoice

KEEPALIVE       = 60    # seconds
RECONNECT_MIN   = 2
RECONNECT_MAX   = 60
STATE_INTERVAL  = 500   # ms, check for changes made using the web interface / buttons
POLL_INTERVAL   = 50    # ms, check for incoming messages
DISCOVERY_PAUSE = 30    # ms, give the renderer some air between discovery messages

def _safe_id(s):
    return ''.join( c if c.isalpha() or c.isdigit() else '_' for c in s )

def _hex_color(rgb):
    return '#{:02x}{:02x}{:02x}'.format(*rgb)

# number of decimals needed for multiples of step
def _decimals(step):
    for n in range(5):
        v = step * 10**n
        if abs(v - round(v)) < 1e-3:
            break
    return n

# An item is something which shows up as an entity in Home Assistant

class NumberItem:
    component = 'number'

    def __init__(self, elem):
        self.elem = elem
        n = _decimals(elem.step)
        self.fmt = '{:.' + str(n) + 'f}'
        # round inwards, limits can be things like pi/2
        self.min = math.ceil(elem.min * 10**n - .01) / 10**n
        self.max = math.floor(elem.max * 10**n + .01) / 10**n

    def config(self):
        return {
            'min': self.fmt.format(self.min),
            'max': self.fmt.format(self.max),
            'step': self.fmt.format(self.elem.step),
            'mode': 'slider',
        }

    def get(self):
        return self.fmt.format( max(self.min, min(self.max, self.elem.getter())) )

    def set(self, payload):
        self.elem._set( { 'value': float(payload) } )

class ColorItem:
    component = 'text'

    def __init__(self, elem):
        self.elem = elem

    def config(self):
        return { 'min': 7, 'max': 7, 'pattern': '^#[0-9a-fA-F]{6}$', 'icon': 'mdi:palette' }

    def get(self):
        return _hex_color(self.elem.getter())

    def set(self, payload):
        self.elem._set( { 'value': payload } )

class ChoiceItem:
    component = 'select'

    def __init__(self, elem):
        self.elem = elem

    def config(self):
        return { 'options': self.elem.choices }

    def get(self):
        try:
            return self.elem.choices[int(self.elem.getter())]
        except (TypeError, IndexError):
            return 'None' # nothing selected

    def set(self, payload):
        self.elem._set( { 'value': self.elem.choices.index(payload) } )

class ActionItem:
    component = 'button'

    def __init__(self, elem):
        self.elem = elem

    def config(self):
        return {}

    def get(self):
        return None

    def set(self, payload):
        self.elem._set( {} )

class LightItem:
    component = 'light'

    def __init__(self, mqtt):
        self.mqtt = mqtt

    def config(self):
        return {
            'schema': 'json',
            'brightness': True,
            'brightness_scale': 100,
            'supported_color_modes': ['rgb'],
            'effect': True,
            'effect_list': self.mqtt.captions(),
        }

    # first colour of the current animation
    def _color(self):
        for item in self.mqtt.current_items():
            if isinstance(item, ColorItem):
                return item
        return None

    def get(self):
        player = self.mqtt.player
        color = self._color()
        r, g, b = color.elem.getter() if color else (255, 255, 255)
        return ujson.dumps( {
            'state': 'ON' if player.is_on() else 'OFF',
            'brightness': max(1, round(player.get_brightness()*100)),
            'effect': self.mqtt.caption(player.get_current()),
            'color_mode': 'rgb',
            'color': { 'r': r, 'g': g, 'b': b },
        } )

    def set(self, payload):
        player = self.mqtt.player
        cmd = ujson.loads(payload)

        if cmd.get('state') == 'OFF':
            player.off()
            return

        if 'effect' in cmd:
            self.mqtt.select(cmd['effect'])
        elif player.is_off():
            player.on()

        if 'brightness' in cmd:
            self.mqtt.form['brightness']._set( { 'value': max(.01, min(1., cmd['brightness']/100)) } )

        if 'color' in cmd:
            color, c = self._color(), cmd['color']
            if color:
                color.set(_hex_color( (c['r'], c['g'], c['b']) ))

class AnimationItem:
    component = 'select'

    def __init__(self, mqtt):
        self.mqtt = mqtt

    def config(self):
        return { 'options': self.mqtt.captions(), 'icon': 'mdi:animation-play' }

    def get(self):
        return self.mqtt.caption(self.mqtt.player.get_current())

    def set(self, payload):
        self.mqtt.select(payload)


_item_types = { Slider: NumberItem, Color: ColorItem, MultipleChoice: ChoiceItem }

class MQTT:

    def __init__(self, player, form, animations):
        import machine, ubinascii

        self.player = player
        self.form = form
        self._animations = animations

        device_id = ubinascii.hexlify(machine.unique_id()).decode()
        self._id = 'greatcircles_' + device_id
        self._base = 'greatcircles/' + device_id
        self._availability = self._base + '/availability'
        self._device = {
            'identifiers': [self._id],
            'name': config.mqtt_name,
            'manufacturer': 'brainsmoke',
            'model': config.model_dir.split('/')[-1],
            'configuration_url': '{}://{}/'.format('https' if config.use_tls else 'http', wifi.wlan.ifconfig()[0]),
        }

        self._client = None
        self._running = False
        self._stopped = True
        self._published = {} # path -> last published state
        self._changed = None # path of the last received command

        self._items = {}     # path -> item
        self._order = []     # (path, name, category)
        self._ani_paths = {} # animation -> [ path, ... ]

        self._add('light', None, LightItem(self))
        self._add('animation', 'Animation', AnimationItem(self))
        self._add('previous', 'Previous animation', ActionItem(form['previous']))
        self._add('next', 'Next animation', ActionItem(form['next']))
        self._add('gamma', 'Gamma', NumberItem(form['gamma']), 'config')

        for animation in player.get_names():
            paths = self._ani_paths[animation] = []
            for name, elem in animations[animation].items():
                if type(elem) in _item_types:
                    path = 'ani/' + animation + '/' + name
                    self._add(path, self.caption(animation) + ' ' + name.replace('_', ' '),
                              _item_types[type(elem)](elem), 'config')
                    paths.append(path)

        self._names = player.get_names()

    def _add(self, path, name, item, category=None):
        self._items[path] = item
        self._order.append( (path, name, category) )

    # animations

    def caption(self, name):
        return self._animations[name].caption

    def captions(self):
        return [ self.caption(name) for name in self.player.get_names() ]

    def select(self, caption):
        for name in self.player.get_names():
            if self.caption(name) == caption:
                self.player.select(name)
                return
        raise ValueError("no such animation: {}".format(caption))

    def _current_paths(self):
        return self._ani_paths[self.player.get_current()]

    def current_items(self):
        return [ self._items[path] for path in self._current_paths() ]

    # publishing

    def _publish(self, topic, payload):
        # encode, umqtt needs len() to be the number of bytes
        self._client.publish(topic.encode(), payload.encode(), retain=True)

    def _publish_discovery(self, path, name, category):
        item = self._items[path]
        entity = item.config()
        entity.update( {
            '~': self._base,
            'name': name,
            'unique_id': self._id + '_' + _safe_id(path),
            'availability_topic': self._availability,
            'command_topic': '~/' + path + '/set',
            'device': self._device,
        } )
        if item.component != 'button':
            entity['state_topic'] = '~/' + path + '/state'
        if category:
            entity['entity_category'] = category

        topic = '/'.join( (config.mqtt_discovery_prefix, item.component, self._id, _safe_id(path), 'config') )
        self._publish(topic, ujson.dumps(entity))

    def _publish_state(self, path, force=False):
        value = self._items[path].get()
        if value != None and (force or self._published.get(path) != value):
            self._publish(self._base + '/' + path + '/state', value)
            self._published[path] = value

    def _publish_changes(self):
        names = self.player.get_names()
        if names != self._names: # the player drops animations that crash
            self._names = names
            for path, name, category in self._order[:2]:
                self._publish_discovery(path, name, category)

        for path in ['light', 'animation', 'gamma'] + self._current_paths():
            self._publish_state(path)

    # receiving

    def _on_message(self, topic, payload):
        path = topic.decode('utf-8')[len(self._base)+1:-len('/set')]
        if path not in self._items:
            return
        try:
            self._items[path].set(payload.decode('utf-8'))
        except Exception as err: # bad input
            print("[mqtt] {}: {}".format(path, repr(err)))
        self._changed = path

    # connection

    def _session(self):
        user, password = config.mqtt_user, config.mqtt_password
        client = self._client = MQTTClient(self._id, config.mqtt_host, port=config.mqtt_port,
                                           user=user and user.encode(), password=(password or '').encode(),
                                           keepalive=KEEPALIVE)
        client.set_callback(self._on_message)
        client.set_last_will(self._availability, 'offline', retain=True)
        client.connect()
        print("[mqtt] connected to {}".format(config.mqtt_host))
        self._delay = RECONNECT_MIN

        client.subscribe(self._base + '/+/set')
        client.subscribe(self._base + '/ani/+/+/set')

        for path, name, category in self._order:
            self._publish_discovery(path, name, category)
            self._publish_state(path, force=True)
            utime.sleep_ms(DISCOVERY_PAUSE)

        self._publish(self._availability, 'online')

        t_state = t_ping = utime.ticks_ms()
        while self._running:
            self._changed = None
            busy = client.check_msg() != None
            now = utime.ticks_ms()

            if self._changed != None:
                # even if unchanged, so HA reverts to the old value if the new one was rejected
                self._publish_state(self._changed, force=True)

            if self._changed != None or utime.ticks_diff(now, t_state) >= STATE_INTERVAL:
                self._publish_changes()
                t_state = now

            if utime.ticks_diff(now, t_ping) >= KEEPALIVE*500:
                client.ping()
                t_ping = now

            utime.sleep_ms(5 if busy else POLL_INTERVAL)

        self._publish(self._availability, 'offline')
        client.disconnect()

    def _run(self):
        self._delay = RECONNECT_MIN
        try:
            while self._running:
                try:
                    self._session()
                except Exception as err:
                    print("[mqtt] {}, retrying in {}s".format(repr(err), self._delay))

                try:
                    self._client.sock.close()
                except Exception:
                    pass

                for _ in range(self._delay*10):
                    if not self._running:
                        break
                    utime.sleep_ms(100)
                self._delay = min(RECONNECT_MAX, self._delay*2)
        finally:
            self._stopped = True

    def start(self):
        self._running, self._stopped = True, False
        _thread.start_new_thread(self._run, ())

    # waits at most timeout ms, the thread might be blocked on the network
    def stop(self, timeout=1000):
        self._running = False
        t = utime.ticks_ms()
        while not self._stopped and utime.ticks_diff(utime.ticks_ms(), t) < timeout:
            utime.sleep_ms(20)
