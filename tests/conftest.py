import sys
import types
import pytest


def _install_micropython_stubs():
    """Registra stubs leves dos módulos exclusivos do MicroPython para rodar no PC."""
    if "micropython" not in sys.modules:
        mp = types.ModuleType("micropython")
        mp.const = lambda x: x
        sys.modules["micropython"] = mp

    if "framebuf" not in sys.modules:
        fb = types.ModuleType("framebuf")
        fb.MONO_VLSB = 0

        class FrameBuffer:
            def __init__(self, buffer, width, height, fmt):
                self._buffer = buffer
                self.width = width
                self.height = height
                self.fmt = fmt

            def fill(self, col):
                pass

            def text(self, string, x, y, col=1):
                pass

        fb.FrameBuffer = FrameBuffer
        sys.modules["framebuf"] = fb

    if "machine" not in sys.modules:
        machine = types.ModuleType("machine")

        class FakePin:
            OUT = 1
            IN = 0

            def __init__(self, pin_id, mode=None):
                self.pin_id = pin_id
                self.mode = mode
                self.current_value = 0

            def value(self, val=None):
                if val is None:
                    return self.current_value
                self.current_value = val

        class FakePWM:
            def __init__(self, pin):
                self.pin = pin
                self.current_freq = None
                self.current_duty_u16 = None
                self.deinitialized = False

            def freq(self, val=None):
                if val is None:
                    return self.current_freq
                self.current_freq = val

            def duty_u16(self, val=None):
                if val is None:
                    return self.current_duty_u16
                self.current_duty_u16 = val

            def deinit(self):
                self.deinitialized = True

        class FakeI2C:
            def __init__(self, bus_id, sda=None, scl=None, freq=400000):
                self.bus_id = bus_id
                self.sda = sda
                self.scl = scl
                self.freq = freq

            def scan(self):
                return [0x38, 0x3C]

            def writeto(self, addr, buf):
                pass

            def readfrom(self, addr, nbytes):
                return bytes(nbytes)

        machine.Pin = FakePin
        machine.PWM = FakePWM
        machine.I2C = FakeI2C
        sys.modules["machine"] = machine


_install_micropython_stubs()


class FakeClock:
    """Relógio determinístico para simular horas de secagem instantaneamente."""

    def __init__(self, initial=1000.0):
        self.now = float(initial)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    def sleep(self, seconds):
        self.now += seconds


class HardwareSpy:
    """Espiona estados físicos dos pinos, servo, OLED e ordem de eventos."""

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.events = []

        self.ptc_pin = FakeActuatorPin("ptc", self.events)
        self.exaustor_pin = FakeActuatorPin("exaustor", self.events)
        self.servo = FakeServo(self.events)
        self.oled = FakeOLED()

    def ligar_ptc(self):
        self.ptc_pin.value(1)

    def desligar_ptc(self):
        self.ptc_pin.value(0)

    def ligar_exaustor(self):
        import main

        self.servo.move(main.SERVO_OPEN)
        self.events.append("sleep:1")
        self.clock.sleep(1)
        self.exaustor_pin.value(1)

    def desligar_exaustor(self):
        import main

        self.exaustor_pin.value(0)
        self.servo.move(main.SERVO_CLOSE)
        self.events.append("sleep:1")
        self.clock.sleep(1)


class FakeActuatorPin:
    def __init__(self, name, events):
        self.name = name
        self.events = events
        self.state = 0

    def value(self, val=None):
        if val is None:
            return self.state
        self.state = val
        self.events.append(f"{self.name}:{val}")


class FakeServo:
    def __init__(self, events):
        self.events = events
        self.angle = None
        self.stopped = False

    def move(self, angle):
        self.angle = angle
        self.events.append(f"servo:{angle}")

    def stop(self):
        self.stopped = True
        self.events.append("servo:stop")


class FakeOLED:
    def __init__(self):
        self.lines = []
        self.fill_count = 0
        self.show_count = 0
        self.frames = []

    def fill(self, col):
        self.fill_count += 1
        self.lines = []

    def text(self, string, x, y):
        self.lines.append((string, x, y))

    def show(self):
        self.show_count += 1
        self.frames.append(list(self.lines))


class ScriptedSensor:
    """Sensor AHT20 simulado que entrega uma sequência programada de leituras."""

    def __init__(self, readings):
        # Cada item pode ser (temp, hum), None (falha busy), ou Exception
        self._readings = list(readings)
        self._idx = 0
        self._current = (25.0, 50.0)

    def start_measurement_ready(self):
        if self._idx >= len(self._readings):
            raise StopIteration("Fim das leituras simuladas")
        item = self._readings[self._idx]
        self._idx += 1

        if isinstance(item, Exception):
            raise item
        if item is None:
            return False

        self._current = item
        return True

    def get_temperature_C(self):
        return self._current[0]

    def get_humidity_RH(self):
        return self._current[1]


@pytest.fixture
def clock():
    return FakeClock(initial=1000.0)


@pytest.fixture
def hw(clock):
    return HardwareSpy(clock)


@pytest.fixture
def controller(hw, clock):
    import main

    return main.SecadoraController(
        ligar_ptc_fn=hw.ligar_ptc,
        desligar_ptc_fn=hw.desligar_ptc,
        ligar_exaustor_fn=hw.ligar_exaustor,
        desligar_exaustor_fn=hw.desligar_exaustor,
        time_fn=clock,
    )
