from machine import I2C, Pin
from time import sleep, time
import sys

from libs.servo import Servo
from libs.ssd1306 import SSD1306_I2C
import libs.DFRobot_AHT20 as DFRobot_AHT20

# Parâmetros térmicos - Perfil único otimizado (PLA + PETG, fluxo PTC a ~45°)
TEMP_ON = 50.0       # Liga o PTC ao cair para 50.0 °C
TEMP_OFF = 52.5      # Desliga o PTC em 52.5 °C (mantém média ~51.3 °C, seguro p/ PLA)
TEMP_MEDIO = 50.5    # Temperatura mínima para liberar purga de umidade

# Segurança térmica em 2 níveis
TEMP_ALERTA = 56.0   # Nível 1: desliga PTC e força exaustor até voltar a TEMP_OFF
TEMP_CRITICA = 60.0  # Nível 2: corte de emergência definitivo (possível falha física)

# Parâmetros de umidade e ciclo do exaustor
HUM_ON = 22               # Liga o exaustor acima de 22% (se temp >= TEMP_MEDIO)
HUM_OFF = 18              # Desliga o exaustor antes do tempo máximo se atingir 18%
EXAUSTOR_MAX_TIME = 60    # Tempo máximo de cada purga (segundos)
EXAUSTOR_COOLDOWN = 300   # Intervalo fechado entre purgas (5 min) para extrair umidade

SERVO_OPEN = 50
SERVO_CLOSE = 148

MAX_FALHAS_SENSOR = 5  # Tolerância a ruído pontual no I2C antes de abortar
SPINNER_FRAMES = ["|", "/", "-", "\\"]


def formatar_tempo(tempo_total):
    """Formata segundos decorridos em HH:MM:SS."""
    horas = int(tempo_total // 3600)
    minutos = int((tempo_total % 3600) // 60)
    segundos = int(tempo_total % 60)
    return f"{horas:02d}:{minutos:02d}:{segundos:02d}"


def atualizar_oled(
    oled,
    temperatura,
    umidade,
    ptc_ligado,
    exaustor_ligado,
    alerta_termico,
    tempo_total,
    spinner_char,
):
    """Renderiza o estado completo da secadora em um único frame no OLED."""
    oled.fill(0)
    oled.text(f"Temp: {temperatura:.1f}C", 0, 0)
    oled.text(f"Umid: {umidade:.1f}%", 0, 10)
    oled.text(f"PTC: {'ON' if ptc_ligado else 'OFF'}", 0, 25)

    if alerta_termico:
        oled.text("Exaust: ALERTA", 0, 35)
    else:
        oled.text(f"Exaustor: {'ON' if exaustor_ligado else 'OFF'}", 0, 35)

    oled.text(f"Tempo: {formatar_tempo(tempo_total)}", 0, 45)
    oled.text(spinner_char, 120, 54)
    oled.show()


def exibir_erro_critico_oled(oled, temperatura):
    """Exibe tela fixa de bloqueio por temperatura crítica no OLED."""
    oled.fill(0)
    oled.text("ERRO SEGURANCA!", 0, 0)
    oled.text(f"Temp: {temperatura:.1f}C", 0, 16)
    oled.text(f"Limite: {TEMP_CRITICA:.1f}C", 0, 28)
    oled.text("Sistema parado.", 0, 44)
    oled.show()


def read_AHT20(sensor_aht20):
    """Lê temperatura e umidade do AHT20 (retorna (None, None) em falha pontual)."""
    try:
        if not sensor_aht20.start_measurement_ready():
            return None, None

        temperature = sensor_aht20.get_temperature_C()
        humidity = sensor_aht20.get_humidity_RH()
        print(f"Temperatura: {temperature:.1f}C, Umidade: {humidity:.1f}%")
        return temperature, humidity

    except Exception as e:
        print("Erro leitura sensor:", e)
        return None, None


class SecadoraController:
    """Máquina de estados de controle térmico, purga de umidade e segurança."""

    def __init__(
        self,
        ligar_ptc_fn,
        desligar_ptc_fn,
        ligar_exaustor_fn,
        desligar_exaustor_fn,
        time_fn=time,
    ):
        self._ligar_ptc = ligar_ptc_fn
        self._desligar_ptc = desligar_ptc_fn
        self._ligar_exaustor = ligar_exaustor_fn
        self._desligar_exaustor = desligar_exaustor_fn
        self._time = time_fn

        self.ptc_ligado = False
        self.exaustor_ligado = False
        self.alerta_termico = False
        self.corte_critico = False
        self.exaustor_inicio = 0
        self.exaustor_ultimo_fim = None  # None libera a 1ª purga ao atingir TEMP_MEDIO
        self.falhas_sensor = 0

    def em_cooldown(self, agora=None):
        """Indica se o exaustor está cumprindo o intervalo fechado entre purgas."""
        if self.exaustor_ultimo_fim is None:
            return False
        if agora is None:
            agora = self._time()
        return (agora - self.exaustor_ultimo_fim) < EXAUSTOR_COOLDOWN

    def atualizar(self, temperatura, umidade):
        """
        Processa uma leitura do sensor e aciona PTC/exaustor conforme necessário.
        Retorna: 'OK', 'FALHA_LEITURA' ou 'CORTE_CRITICO'.
        """
        # Tolerância a falhas pontuais de leitura (ex.: ruído ao chavear o PTC)
        if temperatura is None or umidade is None:
            self.falhas_sensor += 1
            if self.falhas_sensor >= MAX_FALHAS_SENSOR:
                raise RuntimeError("Falha consecutiva na leitura do sensor AHT20")
            return "FALHA_LEITURA"

        self.falhas_sensor = 0
        agora = self._time()

        # --------------------
        # SEGURANÇA TÉRMICA (2 NÍVEIS)
        # --------------------

        # Nível 2: Corte crítico definitivo (ex.: relé/MOSFET travado ligado)
        if temperatura >= TEMP_CRITICA:
            print(
                f"CORTE CRÍTICO: temperatura atingiu {temperatura:.1f}C (>= {TEMP_CRITICA}C)"
            )
            self._desligar_ptc()
            self.ptc_ligado = False
            self.corte_critico = True
            return "CORTE_CRITICO"

        # Nível 1: Alívio ativo de inércia térmica sem interromper a secagem
        if temperatura >= TEMP_ALERTA and not self.alerta_termico:
            self.alerta_termico = True
            print(f"ALERTA TÉRMICO ({temperatura:.1f}C): resfriando com exaustor...")
            if self.ptc_ligado:
                self._desligar_ptc()
                self.ptc_ligado = False
            if not self.exaustor_ligado:
                self._ligar_exaustor()
                self.exaustor_ligado = True
                self.exaustor_inicio = self._time()

        elif self.alerta_termico and temperatura <= TEMP_OFF:
            self.alerta_termico = False
            print("Temperatura normalizada, retomando ciclo normal")
            if self.exaustor_ligado:
                self._desligar_exaustor()
                self.exaustor_ligado = False
                self.exaustor_ultimo_fim = self._time()

        # --------------------
        # CONTROLE DO PTC E EXAUSTOR (OPERAÇÃO NORMAL)
        # --------------------

        if not self.alerta_termico:
            # Histerese do aquecedor PTC (50.0 °C a 52.5 °C)
            if not self.ptc_ligado and temperatura <= TEMP_ON:
                self._ligar_ptc()
                self.ptc_ligado = True
                print("PTC LIGADO")

            elif self.ptc_ligado and temperatura >= TEMP_OFF:
                self._desligar_ptc()
                self.ptc_ligado = False
                print("PTC DESLIGADO")

            # Só abre purga se aquecido (>= TEMP_MEDIO), úmido (>= HUM_ON) e fora do cooldown
            if (
                not self.exaustor_ligado
                and not self.em_cooldown(agora)
                and umidade >= HUM_ON
                and temperatura >= TEMP_MEDIO
            ):
                self._ligar_exaustor()
                self.exaustor_ligado = True
                self.exaustor_inicio = self._time()
                print("EXAUSTOR LIGADO")

            elif self.exaustor_ligado:
                tempo_ligado = agora - self.exaustor_inicio

                # Fecha quando a umidade baixa (<= 18%) ou ao atingir o teto de 60s
                if umidade <= HUM_OFF or tempo_ligado >= EXAUSTOR_MAX_TIME:
                    self._desligar_exaustor()
                    self.exaustor_ligado = False
                    self.exaustor_ultimo_fim = self._time()
                    print("EXAUSTOR DESLIGADO (iniciando cooldown)")

        return "OK"


def executar_secadora(
    sensor_aht20,
    oled,
    servo,
    ptc,
    exaustor,
    time_fn=time,
    sleep_fn=sleep,
):
    """Executa o loop principal da secadora garantindo desligamento seguro ao sair."""

    def ligar_ptc():
        ptc.value(1)

    def desligar_ptc():
        ptc.value(0)

    def ligar_exaustor():
        servo.move(SERVO_OPEN)  # Abrir duto antes de acionar a ventoinha
        sleep_fn(1)
        exaustor.value(1)

    def desligar_exaustor():
        exaustor.value(0)      # Desligar ventoinha antes de fechar o duto
        servo.move(SERVO_CLOSE)
        sleep_fn(1)

    controller = SecadoraController(
        ligar_ptc_fn=ligar_ptc,
        desligar_ptc_fn=desligar_ptc,
        ligar_exaustor_fn=ligar_exaustor,
        desligar_exaustor_fn=desligar_exaustor,
        time_fn=time_fn,
    )

    spinner_idx = 0

    try:
        servo.move(SERVO_CLOSE)  # Iniciar com duto fechado para aquecer rápido
        inicio = time_fn()

        while True:
            temperatura, umidade = read_AHT20(sensor_aht20)
            resultado = controller.atualizar(temperatura, umidade)

            if resultado == "FALHA_LEITURA":
                sleep_fn(1)
                continue

            if resultado == "CORTE_CRITICO":
                exibir_erro_critico_oled(oled, temperatura)
                break

            tempo_total = time_fn() - inicio
            atualizar_oled(
                oled=oled,
                temperatura=temperatura,
                umidade=umidade,
                ptc_ligado=controller.ptc_ligado,
                exaustor_ligado=controller.exaustor_ligado,
                alerta_termico=controller.alerta_termico,
                tempo_total=tempo_total,
                spinner_char=SPINNER_FRAMES[spinner_idx],
            )
            spinner_idx = (spinner_idx + 1) % len(SPINNER_FRAMES)

            sleep_fn(1)

    finally:
        print("Desligando PTC e Exaustor...")
        desligar_ptc()
        if controller.exaustor_ligado:
            desligar_exaustor()
            print("EXAUSTOR DESLIGADO")
        else:
            servo.move(SERVO_CLOSE)
            sleep_fn(0.5)
        servo.stop()


def main():
    """Inicializa periféricos do Raspberry Pi Pico e inicia a secadora."""
    servo = Servo(pin=15)

    i2c = I2C(0, sda=Pin(16), scl=Pin(17))
    print("Scan i2c:", i2c.scan())
    Pin("LED", Pin.OUT)

    exaustor = Pin(22, Pin.OUT)
    ptc = Pin(20, Pin.OUT)
    exaustor.value(0)
    ptc.value(0)

    # Iniciar display
    try:
        oled = SSD1306_I2C(width=128, height=64, i2c=i2c)
    except Exception as e:
        print("Erro ao iniciar o display:", e)
        sys.exit(1)

    # Iniciar sensor AHT20
    try:
        sensor_aht20 = DFRobot_AHT20.DFRobot_AHT20(i2c)
        if sensor_aht20.begin() != True:
            print("Failed to start sensor")
            sys.exit(1)
    except Exception as e:
        print("Erro ao iniciar o sensor AHT20:", e)
        sys.exit(1)

    executar_secadora(
        sensor_aht20=sensor_aht20,
        oled=oled,
        servo=servo,
        ptc=ptc,
        exaustor=exaustor,
    )


if __name__ == "__main__":
    main()
